from __future__ import annotations

import hashlib
import json

import pytest
from test_accountable_planning_approval import BASELINE, Lifecycle, _spec
from test_objective_governance import _challenge, _evaluation, _plan

from stagemesh import objective_delivery as delivery
from stagemesh.contracts import canonical_contract_json, parse_contract
from stagemesh.domain import EvidenceKind, EvidenceStatus, ExecutionKind, ExecutionStatus
from stagemesh.objective_attachment import attach_objective
from stagemesh.objective_governance import (
    save_objective_challenge,
    save_objective_evaluation,
    save_objective_plan,
)

SHA = 'a' * 40


@pytest.fixture
def case(tmp_path):
    obj = Lifecycle(tmp_path)
    config_path = obj.root / '.stagemesh/config.json'
    config = json.loads(config_path.read_text())
    config['github'] = {'owner': 'fixture', 'repo': 'project'}
    config.setdefault('routing', {})['require_independent_review'] = False
    config_path.write_text(json.dumps(config), encoding='utf-8')
    canonical = canonical_contract_json(parse_contract({'objective': 'Synthetic exact evidence', 'allowed_files': ['src/x.py'], 'required_tests': []}))
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    obj.store.conn.execute('UPDATE task_contracts SET digest=?, canonical_json=? WHERE task_id=?', (digest, canonical, obj.task_id))
    obj.store.conn.commit()
    spec = _spec()
    spec['contract_hash'] = digest
    obj.write_plan(spec)
    obj.approve()
    payload = _plan()
    payload['tasks'][-1]['id'] = obj.task_id
    obj.plan, _ = save_objective_plan(obj.store, obj.root, payload)
    obj.challenge, _ = save_objective_challenge(obj.store, obj.root, _challenge(obj.plan), obj.plan)
    obj.rows = {}
    for task in obj.plan.plan.tasks:
        if task.id != obj.task_id:
            obj.store.upsert_task(task.title, source='local', source_id=task.id)
            obj.store.set_task_baseline(task.id, BASELINE)
            obj.store.bind_task_contract(task.id, BASELINE, 1, digest, canonical)
        obj.store.add_candidate(task.id, SHA, 'builder', True)
        obj.store.bind_contract(task.id, SHA, BASELINE, 1, digest, canonical)
        for kind in ('VALIDATION', 'REVIEW', 'INTEGRATION'):
            actor = {'VALIDATION': 'stagemesh-validator', 'REVIEW': 'reviewer', 'INTEGRATION': 'stagemesh-integrator'}[kind]
            execution = obj.store.start_execution(task_id=task.id, claim_id=None, kind=ExecutionKind(kind), candidate_sha=SHA, actor=actor)
            bound = {'contract_version': 1, 'contract_hash': digest, 'baseline_sha': BASELINE, 'candidate_sha': SHA}
            extras = {
                'VALIDATION': {'validator': 'contract', 'gates': [], 'findings': []},
                'REVIEW': {'independent_reviewer': True, 'review_execution_invoked': True, 'implementer_provider': 'builder', 'review_provider': 'reviewer', 'findings': []},
                'INTEGRATION': {'integrator': 'builtin', 'integration_ref': None, 'independent_review_verified': True, 'findings': []},
            }[kind]
            eid = obj.store.add_evidence(task.id, SHA, EvidenceKind(kind), EvidenceStatus.PASSED, {**bound, **extras})
            obj.store.finish_execution(execution, ExecutionStatus.SUCCEEDED, SHA)
            obj.rows[(task.id, kind)] = eid
    obj.store.conn.execute("UPDATE tasks SET stage='DONE' WHERE id='implement'")
    obj.store.conn.commit()
    attach_objective(obj.store, obj.root, obj.task_id, 'OBJ-1')
    yield obj
    obj.store.close()


def evaluate(obj, statuses=None, mutate=None):
    payload = _evaluation(obj.plan, statuses, accepted_challenge=obj.challenge)
    payload['implementation_identities'] = ['builder']
    for item in payload['criteria']:
        task = next(t for t in obj.plan.plan.tasks if item['criterion_id'] in t.criterion_ids)
        row = obj.store.conn.execute('SELECT * FROM evidence WHERE id=?', (obj.rows[(task.id, 'VALIDATION')],)).fetchone()
        item['evidence_refs'] = [delivery.evidence_reference(dict(row))]
    if mutate:
        mutate(payload)
    return save_objective_evaluation(obj.store, obj.root, payload, obj.plan, obj.challenge)


def decide(obj, boundary='delivery'):
    return delivery.check_objective_delivery(obj.store, obj.root, obj.task_id, SHA, boundary=boundary)


def test_missing_evaluation_blocks_despite_passing_component_evidence(case):
    decision = decide(case)
    assert not decision.allowed
    assert decision.reason == 'objective_evaluation_missing'
    assert decision.owner == 'design_requirements'


@pytest.mark.parametrize('status,reason', [('FAIL', 'objective_not_achieved'), ('UNKNOWN', 'objective_inconclusive')])
def test_computed_outcome_blocks_even_with_green_component_tests(case, status, reason):
    evaluate(case, {'feature': 'PASS', 'restart': status})
    decision = decide(case)
    assert not decision.allowed and decision.reason == reason
    assert case.store.latest_candidate(case.task_id)['sha'] == SHA


def test_exact_achieved_evaluation_is_allowed_and_receipt_idempotent(case):
    evaluate(case)
    first = decide(case)
    assert first.allowed
    assert decide(case) == first
    rows = case.store.conn.execute('SELECT payload FROM audit_events WHERE event_type=?', (delivery.DECISION_EVENT,)).fetchall()
    assert len(rows) == 1
    receipt = json.loads(rows[0][0])
    assert len(receipt['inputs']['tasks']) == 2
    assert receipt['inputs']['evaluation_digest']


def test_terminal_future_integration_is_required_only_after_integration(case):
    evaluate(case)
    case.store.conn.execute("DELETE FROM evidence WHERE task_id=? AND kind='INTEGRATION'", (case.task_id,))
    case.store.conn.commit()
    assert decide(case, 'integration').allowed
    assert not decide(case, 'delivery').allowed


def test_component_integration_is_required_at_both_boundaries(case):
    evaluate(case)
    case.store.conn.execute("DELETE FROM evidence WHERE task_id='implement' AND kind='INTEGRATION'")
    case.store.conn.commit()
    assert not decide(case, 'integration').allowed
    assert not decide(case, 'delivery').allowed


@pytest.mark.parametrize('mutation', ['hash', 'task', 'candidate', 'kind', 'extra', 'bool', 'duplicate', 'noncanonical'])
def test_strict_criterion_references_reject_forgery(case, mutation):
    def mutate(payload):
        item = payload['criteria'][0]
        ref = json.loads(item['evidence_refs'][0])
        if mutation == 'hash':
            ref['evidence_digest'] = 'f' * 64
        elif mutation == 'task':
            ref['task_id'] = case.task_id
        elif mutation == 'candidate':
            ref['candidate_sha'] = 'f' * 40
        elif mutation == 'kind':
            ref['kind'] = 'HANDOFF'
        elif mutation == 'extra':
            ref['override'] = True
        elif mutation == 'bool':
            ref['version'] = True
        text = json.dumps(ref, sort_keys=True, separators=(',', ':'))
        if mutation == 'duplicate':
            text = '{"version":1,' + text[1:]
        elif mutation == 'noncanonical':
            text = json.dumps(ref, sort_keys=True)
        item['evidence_refs'] = [text]
    evaluate(case, mutate=mutate)
    assert decide(case).reason == 'objective_evidence_invalid'


@pytest.mark.parametrize('kind,change', [
    ('VALIDATION', {'validator': 'forged'}), ('VALIDATION', {'gates': [{'name': 'x', 'status': 'SKIPPED', 'returncode': 0}]}),
    ('REVIEW', {'review_execution_invoked': False}), ('REVIEW', {'review_provider': 'builder'}),
    ('INTEGRATION', {'integrator': 'forged'}), ('INTEGRATION', {'integration_ref': 'refs/heads/main', 'integration_ref_after': 'f' * 40}),
])
def test_hashed_payload_without_kind_semantics_is_not_evidence(case, kind, change):
    row_id = case.rows[('implement', kind)]
    payload = json.loads(case.store.conn.execute('SELECT payload FROM evidence WHERE id=?', (row_id,)).fetchone()[0])
    case.store.conn.execute('UPDATE evidence SET payload=? WHERE id=?', (json.dumps({**payload, **change}), row_id))
    case.store.conn.commit()
    evaluate(case)
    assert decide(case).reason == 'objective_evidence_invalid'


@pytest.mark.parametrize('mutation', ['duplicate', 'latest_failed', 'execution_failed', 'no_execution', 'contract', 'baseline', 'candidate'])
def test_current_store_proof_cannot_be_replaced_by_old_success(case, mutation):
    evaluate(case)
    store = case.store
    if mutation == 'duplicate':
        row = store.conn.execute('SELECT * FROM evidence WHERE id=?', (case.rows[('implement', 'VALIDATION')],)).fetchone()
        store.add_evidence('implement', SHA, EvidenceKind.VALIDATION, EvidenceStatus.PASSED, json.loads(row['payload']))
    elif mutation == 'latest_failed':
        store.add_evidence('implement', SHA, EvidenceKind.VALIDATION, EvidenceStatus.FAILED, {})
    elif mutation == 'execution_failed':
        store.conn.execute("UPDATE executions SET status='FAILED' WHERE task_id='implement' AND kind='REVIEW'")
    elif mutation == 'no_execution':
        store.conn.execute("DELETE FROM executions WHERE task_id='implement' AND kind='REVIEW'")
    elif mutation == 'contract':
        store.conn.execute("UPDATE task_contracts SET digest=? WHERE task_id='implement'", ('e' * 64,))
    elif mutation == 'baseline':
        store.conn.execute("UPDATE task_baselines SET baseline_sha=? WHERE task_id='implement'", ('e' * 40,))
    else:
        store.add_candidate('implement', 'f' * 40, 'builder', True)
    store.conn.commit()
    assert decide(case).reason == 'objective_evidence_invalid'


def test_failed_implementer_cannot_self_evaluate_with_omitted_identity(case):
    case.run(ExecutionKind.IMPLEMENTATION, 'FIXTURE-EVALUATOR', SHA, ExecutionStatus.FAILED)
    evaluate(case)
    assert decide(case).reason == 'objective_evidence_invalid'


def test_unchanged_decision_survives_reopen_and_changed_input_gets_new_receipt(case):
    from stagemesh.persistence import Store
    evaluate(case)
    first = decide(case)
    path = case.store.db_path
    case.store.close()
    case.store = Store(path)
    assert decide(case) == first
    case.store.add_evidence('implement', SHA, EvidenceKind.REVIEW, EvidenceStatus.UNKNOWN, {})
    changed = decide(case)
    assert not changed.allowed and changed.receipt_digest != first.receipt_digest
    assert decide(case) == changed


def test_stray_objective_artifacts_do_not_enable_gate(case):
    from stagemesh.objective_attachment import ATTACHMENT_EVENT, _directory
    for path in _directory(case.root, case.task_id).glob('*.json'):
        path.unlink()
    case.store.conn.execute('DELETE FROM audit_events WHERE event_type=?', (ATTACHMENT_EVENT,))
    case.store.conn.commit()
    assert decide(case) is None


@pytest.mark.parametrize('mutation', ['bool_version', 'duplicate_key'])
def test_malformed_evaluation_artifact_is_rejected_even_with_matching_semantic_digest(case, mutation):
    _, path = evaluate(case)
    text = path.read_text()
    if mutation == 'bool_version':
        text = text.replace('"version":1', '"version":true')
    else:
        text = '{"version":1,' + text[1:]
    path.write_text(text, encoding='utf-8')
    assert decide(case).reason == 'objective_evidence_invalid'


@pytest.mark.parametrize('mutation', ['incomplete_component', 'ambiguous_candidate', 'future_integration', 'wrong_evaluation_candidate', 'duplicate_evaluation', 'missing_evaluation_receipt', 'receipt_forgery'])
def test_additional_evaluation_and_dependency_identity_failures(case, mutation):
    if mutation == 'future_integration':
        def future(payload):
            row = case.store.conn.execute('SELECT * FROM evidence WHERE id=?', (case.rows[(case.task_id, 'INTEGRATION')],)).fetchone()
            payload['criteria'][-1]['evidence_refs'] = [delivery.evidence_reference(dict(row))]
        evaluate(case, mutate=future)
        assert decide(case, 'integration').reason == 'objective_evidence_invalid'
        return
    if mutation == 'wrong_evaluation_candidate':
        evaluate(case, mutate=lambda payload: payload.update(candidate_sha='f' * 40))
    else:
        frozen, _ = evaluate(case)
        if mutation == 'incomplete_component':
            case.store.conn.execute("UPDATE tasks SET stage='REVIEW' WHERE id='implement'")
        elif mutation == 'ambiguous_candidate':
            case.store.add_candidate('implement', 'f' * 40, 'builder', True)
            case.store.conn.execute("UPDATE candidates SET created_at=1 WHERE task_id='implement'")
        elif mutation == 'duplicate_evaluation':
            evaluate(case, mutate=lambda payload: payload.update(runner_identity='another-runner'))
        elif mutation == 'missing_evaluation_receipt':
            case.store.conn.execute("DELETE FROM audit_events WHERE event_type='objective.evaluation_recorded'")
        else:
            case.store.conn.execute("UPDATE audit_events SET payload='{}' WHERE event_type='objective.evaluation_recorded'")
        case.store.conn.commit()
    assert decide(case).reason == 'objective_evidence_invalid'


@pytest.mark.parametrize('mutation', ['missing_digest', 'wrong_digest', 'duplicate', 'extra', 'bad_json', 'bool_version', 'conflicting_input', 'outer_task', 'inner_task'])
def test_malformed_decision_history_blocks_without_replacing_receipt(case, mutation):
    evaluate(case)
    assert decide(case).allowed
    row = case.store.conn.execute('SELECT * FROM audit_events WHERE event_type=?', (delivery.DECISION_EVENT,)).fetchone()
    payload = json.loads(row['payload'])
    if mutation == 'missing_digest':
        payload.pop('receipt_digest')
    elif mutation == 'wrong_digest':
        payload['receipt_digest'] = '0' * 64
    elif mutation == 'extra':
        payload['override'] = True
    elif mutation == 'bool_version':
        payload['version'] = True
    elif mutation == 'outer_task':
        payload['task_id'] = 'unrelated-task'
    elif mutation == 'inner_task':
        payload['inputs']['task_id'] = 'unrelated-task'
    elif mutation == 'conflicting_input':
        from stagemesh.objective_attachment import _digest
        payload.update(allowed=False, reason='objective_inconclusive', owner='design_requirements')
        payload.pop('receipt_digest')
        payload['receipt_digest'] = _digest(payload)
        case.store.add_audit_event(delivery.DECISION_EVENT, payload)
    if mutation == 'duplicate':
        case.store.add_audit_event(delivery.DECISION_EVENT, payload)
    elif mutation != 'conflicting_input':
        case.store.conn.execute('UPDATE audit_events SET payload=? WHERE id=?', ('{' if mutation == 'bad_json' else json.dumps(payload), row['id']))
        case.store.conn.commit()
    count = case.store.conn.execute('SELECT COUNT(*) FROM audit_events WHERE event_type=?', (delivery.DECISION_EVENT,)).fetchone()[0]
    result = decide(case)
    assert not result.allowed and result.reason == 'objective_evidence_invalid'
    assert case.store.conn.execute('SELECT COUNT(*) FROM audit_events WHERE event_type=?', (delivery.DECISION_EVENT,)).fetchone()[0] == count


def test_readonly_reporting_computes_same_decision_without_writes(case):
    from stagemesh.persistence import Store
    evaluate(case)
    first = delivery.check_objective_delivery(case.store, case.root, case.task_id, SHA, boundary='delivery', record=False)
    assert first.allowed
    assert case.store.conn.execute('SELECT COUNT(*) FROM audit_events WHERE event_type=?', (delivery.DECISION_EVENT,)).fetchone()[0] == 0
    assert decide(case) == first
    path = case.store.db_path
    case.store.close()
    case.store = Store(path)
    case.store.conn.execute('PRAGMA query_only=ON')
    assert delivery.check_objective_delivery(case.store, case.root, case.task_id, SHA, boundary='delivery', record=False) == first


def test_current_additive_profile_policy_is_required(case, monkeypatch):
    from stagemesh import validation
    from stagemesh.contracts import GateCommand
    evaluate(case)
    monkeypatch.setattr(validation, 'current_profile_gates', lambda *_: (GateCommand('new-policy', ('python', '-V')),))
    assert decide(case).reason == 'objective_evidence_invalid'


def test_incomplete_or_self_reviewing_role_pair_cannot_pass(case):
    row_id = case.rows[('implement', 'REVIEW')]
    payload = json.loads(case.store.conn.execute('SELECT payload FROM evidence WHERE id=?', (row_id,)).fetchone()[0])
    payload.update(review_role='adverse', adverse_review_gate=True, review_roles={'normal': {'provider': 'builder'}})
    case.store.conn.execute('UPDATE evidence SET payload=? WHERE id=?', (json.dumps(payload), row_id))
    case.store.conn.commit()
    evaluate(case)
    assert decide(case).reason == 'objective_evidence_invalid'


def test_required_role_policy_cannot_be_satisfied_by_legacy_single_review(case):
    path = case.root / '.stagemesh/config.json'
    config = json.loads(path.read_text())
    config.setdefault('routing', {})['require_independent_review'] = True
    path.write_text(json.dumps(config), encoding='utf-8')
    evaluate(case)
    assert decide(case).reason == 'objective_evidence_invalid'


@pytest.mark.parametrize('mutation', [None, 'unrelated_tip', 'forged_movement', 'missing_ref'])
def test_real_integrator_advanced_branch_restart_provenance(tmp_path, mutation):
    from stagemesh.git import GitWorkspace
    from stagemesh.integration import Integrator
    project = tmp_path / 'git'
    project.mkdir()
    git = GitWorkspace(project)
    git.init_if_needed()
    git.run('config', 'user.name', 'Fixture Owner')
    git.run('config', 'user.email', 'fixture@example.invalid')
    (project / 'a').write_text('candidate')
    git.commit_all('candidate')
    candidate = git.run('rev-parse', 'HEAD').stdout.strip()
    (project / 'b').write_text('later work')
    git.commit_all('later work')
    tip = git.run('rev-parse', 'HEAD').stdout.strip()
    git.run('update-ref', 'refs/heads/integration', tip)
    payload = {'integrator': 'builtin', 'independent_review_verified': True, 'integration_ref': 'refs/heads/integration'}
    findings = []
    Integrator('refs/heads/integration')._fast_forward(project, candidate, payload, findings)
    assert not findings and payload['integration_method'] == 'already_integrated'
    if mutation == 'unrelated_tip':
        git.run('checkout', '--orphan', 'unrelated')
        git.run('rm', '-rf', '.')
        (project / 'other').write_text('unrelated')
        git.commit_all('unrelated')
        git.run('update-ref', 'refs/heads/integration', git.run('rev-parse', 'HEAD').stdout.strip())
    elif mutation == 'forged_movement':
        payload['integration_method'] = 'update_ref_ff_only'
    elif mutation == 'missing_ref':
        git.run('update-ref', '-d', 'refs/heads/integration', destructive_reason='Delete the isolated fixture integration ref to test missing provenance')
    trace = {}
    if mutation:
        with pytest.raises(ValueError):
            delivery._integration_provenance(project, payload, candidate, trace)
    else:
        delivery._integration_provenance(project, payload, candidate, trace)
        assert trace['integration_observation']['current_tip'] == tip


def test_exact_additive_profile_evidence_is_accepted(case, monkeypatch):
    from stagemesh import validation
    from stagemesh.contracts import GateCommand
    monkeypatch.setattr(validation, 'current_profile_gates', lambda *_: (GateCommand('new-policy', ('python', '-V')),))
    for task in case.plan.plan.tasks:
        bound = delivery._binding(case.store, task.id, SHA)
        _, policy = validation.contract_with_current_profile_gates(case.store, case.root, task.id, bound)
        row_id = case.rows[(task.id, 'VALIDATION')]
        payload = json.loads(case.store.conn.execute('SELECT payload FROM evidence WHERE id=?', (row_id,)).fetchone()[0])
        payload.update(current_profile_validation=policy, gates=[{'name': 'new-policy', 'status': 'PASSED', 'returncode': 0, 'command': ['python', '-V']}])
        case.store.conn.execute('UPDATE evidence SET payload=? WHERE id=?', (json.dumps(payload), row_id))
    case.store.conn.commit()
    evaluate(case)
    assert decide(case).allowed


def test_executed_normal_and_adverse_roles_satisfy_current_review_policy(case):
    from stagemesh.config import load_config
    from stagemesh.review_identity import command_snapshot, record_implementation_identity
    path = case.root / '.stagemesh/config.json'
    config = json.loads(path.read_text())
    config['routing']['require_independent_review'] = True
    path.write_text(json.dumps(config), encoding='utf-8')
    policy = load_config(case.root).adverse_review
    for task in case.plan.plan.tasks:
        bound = delivery._binding(case.store, task.id, SHA)
        implementation = case.store.start_execution(task_id=task.id, claim_id=None, kind=ExecutionKind.IMPLEMENTATION, candidate_sha=SHA, actor='builder')
        case.store.finish_execution(implementation, ExecutionStatus.SUCCEEDED, SHA)
        identity = command_snapshot('builder', ('builder', 'implement'))
        record_implementation_identity(case.store, task.id, SHA, implementation, identity)
        roles = {}
        for role, provider in [('normal', 'normal-reviewer'), ('adverse', 'adverse-reviewer')]:
            execution = case.store.start_execution(task_id=task.id, claim_id=None, kind=ExecutionKind.REVIEW, candidate_sha=SHA, actor=provider)
            command = command_snapshot(provider, (provider, 'review'))
            roles[role] = {**command, 'role': role, 'command': 'sha256:' + command['command_digest'],
                           'candidate_sha': SHA, 'contract_hash': bound.digest, 'policy_digest': policy.digest(),
                           'verdict': 'PASS', 'findings': [], 'execution_id': execution, 'executed': True}
            payload = {**bound.evidence_payload(), 'findings': [], 'independent_reviewer': True, 'review_execution_invoked': True,
                       'implementer_provider': 'builder', 'review_provider': provider, 'review_role': role, 'review_roles': dict(roles),
                       'adverse_policy_digest': policy.digest(), 'adverse_review_gate': role == 'adverse',
                       'implementer_command': 'sha256:' + identity['command_digest'], 'implementer_execution_id': implementation,
                       'implementer_origin_candidate': SHA}
            case.store.add_evidence(task.id, SHA, EvidenceKind.REVIEW, EvidenceStatus.PASSED, payload)
            case.store.finish_execution(execution, ExecutionStatus.SUCCEEDED, SHA)
    evaluate(case)
    assert decide(case).allowed


def test_production_single_review_metadata_does_not_claim_role_pair(tmp_path):
    from test_review_terminalization import TASK, JsonReviewAdapter, _project_with_candidate

    from stagemesh.config import load_config
    from stagemesh.contracts import bound_contract_from_record
    from stagemesh.review import Reviewer
    project, store, sha = _project_with_candidate(tmp_path)
    try:
        (project / '.stagemesh/config.json').write_text(json.dumps({'routing': {'require_independent_review': False}}), encoding='utf-8')
        result = Reviewer(adapter=JsonReviewAdapter('{"decision":"PASS"}'), require_independent=True, separate_roles=False).review(store, TASK, sha, project)
        assert result is EvidenceStatus.PASSED
        row = store.conn.execute("SELECT * FROM evidence WHERE task_id=? AND kind='REVIEW' ORDER BY created_at DESC,rowid DESC LIMIT 1", (TASK,)).fetchone()
        payload = json.loads(row['payload'])
        assert 'adverse_policy_digest' in payload and 'adverse_review_gate' in payload and 'review_roles' not in payload
        bound = bound_contract_from_record(dict(store.contract_binding(TASK, sha)))
        delivery._review(store, row, payload, bound, {'codex'}, load_config(project))
    finally:
        store.close()
