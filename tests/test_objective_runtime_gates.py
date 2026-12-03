from __future__ import annotations

import pytest
from test_objective_delivery import SHA, evaluate
from test_objective_delivery import case as case

from stagemesh.domain import EvidenceKind, EvidenceStatus, Stage


def forbidden(*args, **kwargs):
    raise AssertionError('Protected boundary was reached before objective acceptance')


@pytest.mark.parametrize('outcome', ['missing', 'FAIL', 'UNKNOWN'])
@pytest.mark.parametrize('boundary', ['integrator', 'serialized', 'done', 'publication', 'reporting', 'supervisor'])
def test_unachieved_objective_blocks_every_early_runtime_boundary(case, monkeypatch, outcome, boundary):
    if outcome != 'missing':
        evaluate(case, {'feature': 'PASS', 'restart': outcome})
    before = case.snapshot()
    if boundary == 'integrator':
        from stagemesh import integration
        monkeypatch.setattr(integration, 'evaluate_contract', forbidden)
        assert integration.Integrator().integrate(case.store, case.task_id, SHA, case.root) is EvidenceStatus.UNKNOWN
    elif boundary == 'serialized':
        from stagemesh.concurrency import IntegrationLock
        from stagemesh.serialized_integration import SerializedIntegrator
        integrator = SerializedIntegrator('refs/heads/main', True, IntegrationLock(case.root / '.stagemesh/integration.lock'))
        monkeypatch.setattr(integrator, '_reattribute', forbidden)
        assert integrator.integrate(case.store, case.task_id, SHA, case.root) is EvidenceStatus.UNKNOWN
    elif boundary == 'done':
        from stagemesh.coordinator import Coordinator
        coordinator = Coordinator(case.store, case.root)
        monkeypatch.setattr(coordinator, '_integration_durable', lambda *_: True)
        digest = case.store.task_contract(case.task_id)['digest']
        assert coordinator._advance_with_evidence(case.task_id, Stage.INTEGRATE, SHA, EvidenceKind.INTEGRATION, digest) == 0
    elif boundary == 'publication':
        from stagemesh.delivery_state import record_publication
        with pytest.raises(ValueError, match='objective_'):
            record_publication(case.store, case.task_id, 'https://github.com/fixture/project/pull/1', SHA, 'main')
    elif boundary == 'reporting':
        from stagemesh.delivery_state import PR_MERGED_OBSERVED, task_delivery
        case.store.add_audit_event(PR_MERGED_OBSERVED, {'task_id': case.task_id, 'candidate_sha': SHA})
        count = case.store.conn.execute('SELECT COUNT(*) FROM audit_events').fetchone()[0]
        result = task_delivery(case.store, case.task_id)
        assert not result.complete and result.state == 'OBJECTIVE_BLOCKED'
        assert case.store.conn.execute('SELECT COUNT(*) FROM audit_events').fetchone()[0] == count
    else:
        from stagemesh.autonomy.supervisor import Supervisor
        supervisor = Supervisor(case.store, case.root, integration_ref='refs/heads/main')
        monkeypatch.setattr(supervisor, 'provenance', forbidden)
        assert not supervisor.evaluate_merge(case.task_id, ci=None).may_merge
    assert case.snapshot() == before


@pytest.mark.parametrize('outcome', ['missing', 'FAIL', 'UNKNOWN'])
@pytest.mark.parametrize('boundary', ['fast_forward', 'merge_dispatch', 'merge_finalize', 'external_reconcile', 'merge_observation', 'followup_cached'])
def test_cached_and_secondary_delivery_paths_recheck_objective(case, monkeypatch, outcome, boundary):
    from types import SimpleNamespace
    if outcome != 'missing':
        evaluate(case, {'feature': 'PASS', 'restart': outcome})
    if boundary == 'fast_forward':
        from stagemesh.fast_forward import landing_evidence_problem
        assert landing_evidence_problem(case.store, case.task_id, SHA, case.root).startswith('objective_')
    elif boundary in {'merge_dispatch', 'merge_finalize'}:
        from stagemesh.autonomy.decisions import Action
        from stagemesh.autonomy.supervisor import Supervisor
        supervisor = Supervisor(case.store, case.root, integration_ref='refs/heads/main', pull_requests=SimpleNamespace(get=forbidden, merge=forbidden))
        monkeypatch.setattr(supervisor, 'verify_integration', forbidden)
        if boundary == 'merge_dispatch':
            result = supervisor.merge_when_ready(case.task_id, 1)
        else:
            result = supervisor._finalize_landing(case.task_id, SHA, 1, SHA, 'merge', None)
        assert result.action is Action.WAIT and result.observed['owner'] == 'design_requirements'
    elif boundary == 'external_reconcile':
        from stagemesh.task_sources import GitHubOutboundSync
        sync = GitHubOutboundSync(case.store, SimpleNamespace(owner='fixture', repo='project', repository=forbidden, pull_request=forbidden))
        assert not sync.reconcile_merged(case.task_id)
    elif boundary == 'merge_observation':
        from stagemesh.delivery_state import PR_MERGED_OBSERVED, record_observed_merge
        case.store.add_audit_event(PR_MERGED_OBSERVED, {'task_id': case.task_id, 'candidate_sha': SHA})
        count = case.store.conn.execute('SELECT COUNT(*) FROM audit_events WHERE event_type=?', (PR_MERGED_OBSERVED,)).fetchone()[0]
        assert not record_observed_merge(case.store, case.task_id, SHA, repository='fixture/project', pr=1,
                                         published_head_sha=SHA, merged_head_sha=SHA, merge_commit_sha=SHA, base='main', merged_by='owner')
        assert case.store.conn.execute('SELECT COUNT(*) FROM audit_events WHERE event_type=?', (PR_MERGED_OBSERVED,)).fetchone()[0] == count
    else:
        from stagemesh import delivery_followup as followup
        monkeypatch.setattr(followup, 'follow_up_record', lambda *_: {'task_id': case.task_id, 'candidate_sha': SHA})
        monkeypatch.setattr(followup, 'follow_up_active', forbidden)
        monkeypatch.setattr(followup, '_finish', lambda *args, **kwargs: args[4])
        result = followup._wakeup(case.store, case.root, 'fixture-key', None, None, forbidden, forbidden, None, lambda: 0)
        assert result == 'objective_blocked'


def test_achieved_terminal_can_advance_without_a_future_integration_cycle(case):
    from stagemesh.coordinator import Coordinator
    from stagemesh.objective_delivery import check_objective_delivery
    evaluate(case)
    case.store.conn.execute("UPDATE tasks SET stage='INTEGRATE' WHERE id=?", (case.task_id,))
    case.store.conn.commit()
    assert check_objective_delivery(case.store, case.root, case.task_id, SHA, boundary='integration').allowed
    coordinator = Coordinator(case.store, case.root)
    assert coordinator._advance_with_evidence(case.task_id, Stage.INTEGRATE, SHA, EvidenceKind.INTEGRATION,
                                              case.store.task_contract(case.task_id)['digest']) == 1
    assert case.store.get_task(case.task_id)['stage'] == 'DONE'


def test_missing_evaluation_does_not_remediate_or_dispatch_from_integrate(case, monkeypatch):
    from stagemesh.coordinator import Coordinator
    case.store.conn.execute("UPDATE tasks SET stage='INTEGRATE' WHERE id=?", (case.task_id,))
    case.store.conn.commit()
    coordinator = Coordinator(case.store, case.root)
    monkeypatch.setattr(coordinator, '_workspace_intact', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(coordinator, '_remediate_or_block', forbidden)
    monkeypatch.setattr(coordinator.integrator, 'integrate', forbidden)
    assert coordinator._advance_task(case.task_id) == 0
    assert coordinator.last_objective_refusals[-1]['owner'] == 'design_requirements'


@pytest.mark.parametrize('outcome', ['missing', 'FAIL', 'UNKNOWN'])
@pytest.mark.parametrize('boundary', ['issue_closure', 'direct_publisher'])
def test_direct_external_actions_cannot_bypass_objective(case, monkeypatch, outcome, boundary):
    from types import SimpleNamespace
    if outcome != 'missing':
        evaluate(case, {'feature': 'PASS', 'restart': outcome})
    if boundary == 'issue_closure':
        from stagemesh.task_sources import GitHubOutboundSync
        case.store.conn.execute("UPDATE tasks SET source='github',source_id='123' WHERE id=?", (case.task_id,))
        case.store.conn.commit()
        client = SimpleNamespace(remove_issue_label=forbidden, comment_issue=forbidden, close_issue=forbidden)
        sync = GitHubOutboundSync(case.store, client)
        event = sync.publish_done('123', SHA)
        assert case.store.conn.execute('SELECT status FROM source_events WHERE id=?', (event,)).fetchone()[0] == 'OBJECTIVE_BLOCKED'
    else:
        from stagemesh import survivor_wave
        monkeypatch.setattr('stagemesh.config.detect_github_repository', lambda *_: None)
        monkeypatch.setattr(survivor_wave.subprocess, 'run', forbidden)
        record = survivor_wave.TaskRecord(case.task_id, integrated_candidate=SHA)
        with pytest.raises(ValueError, match='objective_'):
            survivor_wave.git_gh_pr_opener(case.root)(record)


def test_evidence_change_during_contract_check_stops_physical_integration(case, monkeypatch):
    from types import SimpleNamespace

    from stagemesh import integration
    evaluate(case)
    count = case.store.conn.execute('SELECT COUNT(*) FROM evidence').fetchone()[0]
    def invalidate(*args, **kwargs):
        case.store.conn.execute("UPDATE evidence SET status='FAILED' WHERE id=?", (case.rows[(case.task_id, 'REVIEW')],))
        case.store.conn.commit()
        return SimpleNamespace(findings=[])
    monkeypatch.setattr(integration, 'evaluate_contract', invalidate)
    monkeypatch.setattr(integration, '_attribution_findings', lambda *_: [])
    integrator = integration.Integrator('refs/heads/main')
    monkeypatch.setattr(integrator, '_fast_forward', forbidden)
    assert integrator.integrate(case.store, case.task_id, SHA, case.root) is EvidenceStatus.UNKNOWN
    assert case.store.conn.execute('SELECT COUNT(*) FROM evidence').fetchone()[0] == count
    execution = case.store.conn.execute("SELECT * FROM executions WHERE actor='stagemesh-integrator' ORDER BY started_at DESC LIMIT 1").fetchone()
    assert execution['status'] == 'FAILED' and execution['result'] == 'objective_evidence_invalid'


@pytest.mark.parametrize('mode,batch', [('local', False), ('pr', False), ('pr', True)])
def test_wave_cannot_report_or_publish_legacy_done_without_objective(case, mode, batch):
    from stagemesh.persistence import Store
    from stagemesh.survivor_wave import RunResult, WaveHooks, run_wave
    def finish(task, steps):
        worker = Store(case.store.db_path)
        try:
            worker.advance_task(task, Stage.DONE)
        finally:
            worker.close()
        return RunResult('DONE')
    hooks = WaveHooks(run_task=finish, advance_baseline=forbidden, open_pr=forbidden,
                      target_sha=lambda: SHA, is_ancestor=lambda *_: True)
    report = run_wave(case.store, [case.task_id], hooks, advance_baselines=False,
                      integration_mode=mode, batch_ci=batch, project=case.root)
    assert not report.ok
    assert report.tasks[0].outcome == 'blocked_needs_decision'
    assert report.tasks[0].landing == 'objective_blocked'
    assert not report.tasks[0].ready_for_merge and report.tasks[0].pr_url is None


@pytest.mark.parametrize('invalidate_late', [False, True])
def test_window_rechecks_objective_after_hosted_validation(tmp_path, monkeypatch, invalidate_late):
    from test_run_window import window

    from stagemesh import run_window as rw
    store, project, _rig, hooks, options, config, kwargs = window(
        tmp_path, ['1'], auto_merge_ff=True, required_checks=('web',), concurrency=1)
    invalid = [not invalidate_late]
    checks = []
    def objective(*args, **kwargs):
        checks.append(invalid[0])
        return 'objective_inconclusive' if invalid[0] else None
    class Merger:
        def validate_records(self, records, deadline):
            if checks:
                invalid[0] = True
        def __call__(self, record, deadline):
            forbidden()
    monkeypatch.setattr(rw, 'objective_delivery_problem', objective)
    try:
        report = rw.run_window(store, project, config, options, hooks,
                               base_ref='refs/heads/main', merge_pr=Merger(), **kwargs)
        assert not report.ok and 'objective_inconclusive' in report.stop_reason
        assert checks == ([False, True] if invalidate_late else [True])
        assert report.tasks[0].pr_state != 'MERGED'
    finally:
        store.close()


def test_already_satisfied_provider_cannot_skip_objective_acceptance(case, monkeypatch):
    from types import SimpleNamespace

    from stagemesh.coordinator import Coordinator
    from stagemesh.domain import ExecutionStatus
    from stagemesh.execution import ExecutionResult
    executor = SimpleNamespace(name='builder', run=lambda *_: ExecutionResult(ExecutionStatus.SUCCEEDED, already_satisfied=True))
    coordinator = Coordinator(case.store, case.root, executor=executor)
    monkeypatch.setattr(coordinator, '_workspace_intact', lambda *_args, **_kwargs: True)
    case.store.advance_task(case.task_id, Stage.IMPLEMENT)
    assert coordinator._advance_task(case.task_id) == 0
    assert case.store.get_task(case.task_id)['stage'] == 'IMPLEMENT'
    assert coordinator.last_objective_refusals[-1]['owner'] == 'design_requirements'
    assert case.store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='task.already_satisfied'").fetchone()[0] == 0


@pytest.mark.parametrize('cached', [False, True])
def test_achieved_objective_cannot_transfer_to_a_different_merged_head(case, cached):
    from stagemesh.delivery_state import PR_MERGED_OBSERVED, record_observed_merge, task_delivery
    evaluate(case)
    changed = 'c' * 40
    if cached:
        case.store.add_audit_event(PR_MERGED_OBSERVED, {'task_id': case.task_id, 'candidate_sha': SHA,
                                  'published_head_sha': SHA, 'merged_head_sha': changed})
    else:
        assert not record_observed_merge(case.store, case.task_id, SHA, repository='fixture/project', pr=1,
                                         published_head_sha=SHA, merged_head_sha=changed, merge_commit_sha=changed,
                                         base='main', merged_by='owner')
    assert task_delivery(case.store, case.task_id).state != 'MERGED'


def test_landing_policy_reads_do_not_write_objective_receipts(case):
    from stagemesh.domain import ExecutionKind
    from stagemesh.fast_forward import landing_evidence_problem
    case.run(ExecutionKind.IMPLEMENTATION, 'builder', SHA)
    evaluate(case)
    case.store.conn.execute('PRAGMA query_only=ON')
    assert landing_evidence_problem(case.store, case.task_id, SHA, case.root) is None


@pytest.mark.parametrize('cached', [False, True])
def test_finish_task_cannot_record_or_reuse_success_after_objective_failure(case, monkeypatch, cached):
    from stagemesh.autonomy.supervisor import OUTCOME_EVENT, Supervisor
    evaluate(case, {'feature': 'PASS', 'restart': 'UNKNOWN'})
    case.store.advance_task(case.task_id, Stage.DONE)
    if cached:
        case.store.add_audit_event(OUTCOME_EVENT, {'task_id': case.task_id, 'completed': True, 'operational_interventions': 0})
    before = case.store.conn.execute('SELECT COUNT(*) FROM audit_events WHERE event_type=?', (OUTCOME_EVENT,)).fetchone()[0]
    supervisor = Supervisor(case.store, case.root)
    monkeypatch.setattr(supervisor, 'provenance', forbidden)
    assert not supervisor.finish_task(case.task_id)
    assert case.store.conn.execute('SELECT COUNT(*) FROM audit_events WHERE event_type=?', (OUTCOME_EVENT,)).fetchone()[0] == before


@pytest.mark.parametrize('invalidate_at', ['label', 'comment'])
def test_issue_closure_rechecks_after_hosted_callbacks(case, invalidate_at):
    from types import SimpleNamespace

    from stagemesh.task_sources import GitHubOutboundSync
    evaluate(case)
    case.store.conn.execute("UPDATE tasks SET source='github',source_id='123' WHERE id=?", (case.task_id,))
    case.store.conn.commit()
    def callback(stage):
        if stage == invalidate_at:
            case.store.conn.execute("UPDATE evidence SET status='FAILED' WHERE id=?", (case.rows[(case.task_id, 'REVIEW')],))
            case.store.conn.commit()
        return SimpleNamespace(status='OK')
    client = SimpleNamespace(remove_issue_label=lambda *_: callback('label'),
                             comment_issue=forbidden if invalidate_at == 'label' else lambda *_: callback('comment'),
                             close_issue=forbidden)
    event = GitHubOutboundSync(case.store, client).publish_done('123', SHA)
    assert case.store.conn.execute('SELECT status FROM source_events WHERE id=?', (event,)).fetchone()[0] == 'OBJECTIVE_BLOCKED'


@pytest.mark.parametrize('invalidate_at', ['list', 'cached', 'branch', 'push', 'rev-list'])
def test_direct_publisher_rechecks_before_each_publication_mutation(case, monkeypatch, invalidate_at):
    import json
    import subprocess

    from stagemesh import survivor_wave
    from stagemesh.delivery_state import PR_CREATION_INTENT
    path = case.root / ".stagemesh" / "config.json"
    config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    config["github"] = {"owner": "fixture", "repo": "project"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config), encoding="utf-8")
    evaluate(case)
    monkeypatch.setattr('stagemesh.config.detect_github_repository', lambda *_: None)
    calls = []
    def run(argv, **kwargs):
        calls.append(tuple(argv))
        stage = 'list' if argv[:3] == ('gh', 'pr', 'list') else argv[1]
        if stage == invalidate_at or (stage == 'list' and invalidate_at == 'cached'):
            case.store.conn.execute("UPDATE evidence SET status='FAILED' WHERE id=?", (case.rows[(case.task_id, 'REVIEW')],))
            case.store.conn.commit()
        if argv[:3] == ('gh', 'pr', 'create'):
            forbidden()
        output = '[]' if stage == 'list' else ''
        if stage == 'remote':
            if argv[-1] != 'origin':
                return subprocess.CompletedProcess(argv, 2, '', 'No such remote')
            output = 'https://github.com/fixture/project.git'
        if stage == 'list' and invalidate_at == 'cached':
            output = json.dumps([{'state': 'OPEN', 'headRefOid': SHA, 'baseRefName': 'main', 'url': 'https://github.com/fixture/project/pull/1'}])
        return subprocess.CompletedProcess(argv, 1 if stage in {'rev-parse', 'config'} else 0, output, '')
    monkeypatch.setattr(survivor_wave.subprocess, 'run', run)
    with pytest.raises(ValueError, match='objective_'):
        survivor_wave.git_gh_pr_opener(case.root)(survivor_wave.TaskRecord(case.task_id, integrated_candidate=SHA))
    assert not list(case.store.task_audit_events(PR_CREATION_INTENT, case.task_id))
    if invalidate_at in {'list', 'cached', 'branch'}:
        assert not any(call[:2] == ('git', 'push') for call in calls)


def real_candidate(case):
    import json
    from test_accountable_planning_approval import _spec

    from stagemesh.git import GitWorkspace
    from stagemesh.objective_attachment import attach_objective, current_attachment
    previous = current_attachment(case.store, case.root, case.task_id)
    git = GitWorkspace(case.root)
    git.init_if_needed()
    git.run('config', 'user.name', 'Fixture Owner')
    git.run('config', 'user.email', 'fixture@example.invalid')
    (case.root / '.gitignore').write_text('.stagemesh/\n')
    (case.root / 'src').mkdir()
    source = case.root / 'src/x.py'
    source.write_text('before\n')
    git.commit_all('baseline')
    baseline = git.run('rev-parse', 'HEAD').stdout.strip()
    source.write_text('after\n')
    git.commit_all('candidate')
    candidate = git.run('rev-parse', 'HEAD').stdout.strip()
    git.run('update-ref', 'refs/heads/integration', candidate)
    conn = case.store.conn
    conn.execute('UPDATE task_baselines SET baseline_sha=?', (baseline,))
    conn.execute('UPDATE task_contracts SET baseline_sha=?', (baseline,))
    conn.execute('UPDATE contract_bindings SET baseline_sha=?, candidate_sha=?', (baseline, candidate))
    conn.execute('UPDATE candidates SET sha=?', (candidate,))
    conn.execute('UPDATE executions SET candidate_sha=? WHERE candidate_sha=?', (candidate, SHA))
    conn.execute('UPDATE evidence SET candidate_sha=?', (candidate,))
    for row in conn.execute('SELECT id,payload FROM evidence').fetchall():
        payload = json.loads(row['payload'])
        payload.update(baseline_sha=baseline, candidate_sha=candidate)
        conn.execute('UPDATE evidence SET payload=? WHERE id=?', (json.dumps(payload), row['id']))
    conn.commit()
    spec = _spec()
    spec.update(baseline_sha=baseline, contract_hash=case.store.task_contract(case.task_id)['digest'])
    case.write_plan(spec)
    case.approve()
    attach_objective(case.store, case.root, case.task_id, 'OBJ-1', expected_attachment=previous['attachment_digest'])
    evaluate(case, mutate=lambda payload: payload.update(candidate_sha=candidate))
    return candidate


@pytest.mark.parametrize('fault', [None, 'changed_head', 'evidence_drift'])
def test_frozen_objective_to_exact_publication_and_merge_survives_reopen(case, fault):
    import json

    from test_exact_delivery import ExactTransport

    from stagemesh.coordinator import Coordinator
    from stagemesh.delivery_state import record_publication, task_delivery
    from stagemesh.github import GitHubClient
    from stagemesh.integration import Integrator
    from stagemesh.objective_delivery import objective_delivery_problem
    from stagemesh.outbound_lifecycle import sync_outbound_outcomes
    from stagemesh.persistence import Store
    from stagemesh.task_sources import GitHubOutboundSync
    sha = real_candidate(case)
    case.store.conn.execute("UPDATE tasks SET source='github',source_id='101',stage='INTEGRATE' WHERE id=?", (case.task_id,))
    case.store.conn.execute("DELETE FROM evidence WHERE task_id=? AND kind='INTEGRATION'", (case.task_id,))
    case.store.conn.commit()
    def reopen():
        path = case.store.db_path
        case.store.close()
        case.store = Store(path)
    reopen()
    assert objective_delivery_problem(case.store, case.task_id, sha, boundary='integration') is None
    assert objective_delivery_problem(case.store, case.task_id, sha) == 'objective_evidence_invalid'
    integrator = Integrator('refs/heads/integration', require_independent_review=True)
    assert integrator.integrate(case.store, case.task_id, sha, case.root) is EvidenceStatus.PASSED
    reopen()
    coordinator = Coordinator(case.store, case.root, integrator=integrator)
    assert coordinator._advance_with_evidence(case.task_id, Stage.INTEGRATE, sha, EvidenceKind.INTEGRATION,
                                             case.store.task_contract(case.task_id)['digest']) == 1
    record_publication(case.store, case.task_id, 'https://github.com/fixture/project/pull/236', sha, 'main')
    reopen()
    assert task_delivery(case.store, case.task_id).state == 'PUBLISHED'
    class Transport(ExactTransport):
        def request(self, method, path, body=None):
            if fault == 'evidence_drift' and path.endswith('/branches/main'):
                case.store.conn.execute("UPDATE evidence SET status='UNKNOWN' WHERE id=?", (case.rows[(case.task_id, 'REVIEW')],))
                case.store.conn.commit()
            status, headers, payload = super().request(method, path.replace('/repos/fixture/project', '/repos/o/r'), body)
            return status, headers, json.loads(json.dumps(payload).replace('o/r', 'fixture/project'))
    transport = Transport(sha, changed_head=fault == 'changed_head')
    transport.merge = transport.tip = sha
    sync = GitHubOutboundSync(case.store, GitHubClient('fixture', 'project', transport), approver_id='github:owner')
    assert sync.reconcile_merged(case.task_id) is (fault is None)
    reopen()
    assert (task_delivery(case.store, case.task_id).state == 'MERGED') is (fault is None)
    sync = GitHubOutboundSync(case.store, GitHubClient('fixture', 'project', transport), approver_id='github:owner')
    for _ in range(2):
        sync_outbound_outcomes(case.store, sync, frozenset({'github'}), [case.store.get_task(case.task_id)], {})
    assert len(transport.calls('PATCH')) == (1 if fault is None else 0)
    assert case.store.latest_candidate(case.task_id)['sha'] == sha
    case.store.conn.execute('PRAGMA query_only=ON')
    assert (task_delivery(case.store, case.task_id).state == 'MERGED') is (fault is None)


@pytest.mark.parametrize('mutation', [None, 'missing_verification', 'wrong_execution', 'legacy_payload'])
def test_real_supervisor_landing_remains_objective_valid_after_final_evidence(case, mutation):
    import json

    from stagemesh.autonomy.decisions import Action
    from stagemesh.autonomy.supervisor import Supervisor
    from stagemesh.delivery_state import task_delivery
    from stagemesh.objective_delivery import objective_delivery_problem
    from stagemesh.persistence import Store
    sha = real_candidate(case)
    supervisor = Supervisor(case.store, case.root, integration_ref='refs/heads/integration')
    result = supervisor._finalize_landing(case.task_id, sha, 1, sha, 'merge', None)
    assert result.action is Action.MERGE
    assert objective_delivery_problem(case.store, case.task_id, sha, case.root) is None
    assert task_delivery(case.store, case.task_id).complete
    row = case.store.conn.execute("SELECT * FROM evidence WHERE task_id=? AND kind='INTEGRATION' ORDER BY created_at DESC,rowid DESC LIMIT 1", (case.task_id,)).fetchone()
    payload = json.loads(row['payload'])
    assert payload['integrator'] == 'pull_request_merge' and payload['integration_execution_id']
    if mutation == 'missing_verification':
        case.store.conn.execute("DELETE FROM audit_events WHERE event_type='autonomy.integrated'")
    elif mutation == 'wrong_execution':
        payload['integration_execution_id'] = 'not-this-execution'
    elif mutation == 'legacy_payload':
        for key in ('integration_execution_id', 'findings', 'independent_review_verified'):
            payload.pop(key)
    if mutation:
        case.store.conn.execute('UPDATE evidence SET payload=? WHERE id=?', (json.dumps(payload), row['id']))
        case.store.conn.commit()
    path = case.store.db_path
    case.store.close()
    case.store = Store(path)
    case.store.conn.execute('PRAGMA query_only=ON')
    if mutation:
        assert objective_delivery_problem(case.store, case.task_id, sha, record=False) == 'objective_evidence_invalid'
        assert not task_delivery(case.store, case.task_id).complete
    else:
        assert objective_delivery_problem(case.store, case.task_id, sha, record=False) is None
        assert task_delivery(case.store, case.task_id).complete


@pytest.mark.parametrize('prior_landing', [False, True])
def test_failed_landing_verification_can_retry_once_without_enabling_delivery(case, monkeypatch, prior_landing):
    from types import SimpleNamespace

    from stagemesh.autonomy.decisions import Action
    from stagemesh.autonomy.supervisor import Supervisor
    from stagemesh.delivery_state import task_delivery
    from stagemesh.persistence import Store
    sha = real_candidate(case)
    supervisor = Supervisor(case.store, case.root, integration_ref='refs/heads/integration')
    if prior_landing:
        assert supervisor._finalize_landing(case.task_id, sha, 1, sha, 'merge', None).action is Action.MERGE
    with monkeypatch.context() as scoped:
        scoped.setattr(supervisor, 'verify_integration', lambda *_args, **_kwargs: SimpleNamespace(verified=False, decision='verification failed'))
        assert supervisor._finalize_landing(case.task_id, sha, 1, sha, 'merge', None) == 'verification failed'
    assert not task_delivery(case.store, case.task_id).complete
    assert not supervisor.finish_task(case.task_id)
    path = case.store.db_path
    case.store.close()
    case.store = Store(path)
    supervisor = Supervisor(case.store, case.root, integration_ref='refs/heads/integration')
    assert supervisor._finalize_landing(case.task_id, sha, 1, sha, 'merge', None).action is Action.MERGE
    assert task_delivery(case.store, case.task_id).complete


@pytest.mark.parametrize('failure', ['twice', 'running', 'interrupted', 'evidence', 'custom_checks'])
def test_landing_recovery_never_retries_unknown_or_exhausted_verification(case, monkeypatch, failure):
    from types import SimpleNamespace

    from stagemesh.autonomy.decisions import Action
    from stagemesh.autonomy.supervisor import Supervisor
    from stagemesh.delivery_state import task_delivery
    from stagemesh.domain import ExecutionKind, ExecutionStatus
    sha = real_candidate(case)
    supervisor = Supervisor(case.store, case.root, integration_ref='refs/heads/integration',
                             post_merge_checks=(forbidden,) if failure == 'custom_checks' else ())
    calls = []
    def fail(*args, **kwargs):
        calls.append(1)
        return SimpleNamespace(verified=False, decision='verification failed')
    monkeypatch.setattr(supervisor, 'verify_integration', fail)
    if failure in {'twice', 'custom_checks'}:
        assert supervisor._finalize_landing(case.task_id, sha, 1, sha, 'merge', None) == 'verification failed'
        if failure == 'twice':
            assert supervisor._finalize_landing(case.task_id, sha, 1, sha, 'merge', None) == 'verification failed'
    else:
        execution = case.store.start_execution(task_id=case.task_id, claim_id=None, kind=ExecutionKind.INTEGRATION,
                                                candidate_sha=sha, actor='stagemesh-supervisor')
        if failure == 'evidence':
            case.store.add_evidence(case.task_id, sha, EvidenceKind.INTEGRATION, EvidenceStatus.FAILED, {})
        if failure != 'running':
            case.store.finish_execution(execution, ExecutionStatus.FAILED, sha,
                                         result='landing_verification_interrupted' if failure == 'interrupted' else 'landing_not_verified')
    before = len(calls)
    assert supervisor._finalize_landing(case.task_id, sha, 1, sha, 'merge', None).action is Action.WAIT
    assert len(calls) == before and not task_delivery(case.store, case.task_id).complete


@pytest.mark.parametrize('merged', [False, True])
def test_landing_retry_dispatch_only_verifies_an_already_merged_pr(case, monkeypatch, merged):
    from types import SimpleNamespace

    from stagemesh.autonomy.decisions import Action
    from stagemesh.autonomy.dependencies import PRState
    from stagemesh.autonomy.supervisor import Supervisor
    from stagemesh.delivery_state import task_delivery
    sha = real_candidate(case)
    supervisor = Supervisor(case.store, case.root, integration_ref='refs/heads/integration')
    with monkeypatch.context() as scoped:
        scoped.setattr(supervisor, 'verify_integration', lambda *_args, **_kwargs: SimpleNamespace(verified=False, decision='failed'))
        assert supervisor._finalize_landing(case.task_id, sha, 1, sha, 'merge', None) == 'failed'
    calls = []
    def get(number):
        calls.append(number)
        return SimpleNamespace(state=PRState.MERGED if merged else PRState.OPEN, head_sha=sha,
                                base_ref='integration', merge_commit_sha=sha)
    supervisor.pull_requests = SimpleNamespace(get=get, merge=forbidden)
    result = supervisor.merge_when_ready(case.task_id, 1, method='merge')
    assert result.action is (Action.MERGE if merged else Action.WAIT)
    assert calls == [1] and task_delivery(case.store, case.task_id).complete is merged
