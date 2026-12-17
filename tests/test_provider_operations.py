"""Durable dispatch budgets; no provider process is invoked by these fixtures."""
from dataclasses import replace
import json

import pytest

from stagemesh.domain import ExecutionStatus
from stagemesh.persistence import Store
from stagemesh.provider_operations import (
    OperationInputs, OperationRefusal, reserve_attempt, finish_attempt, bind_process,
)
from stagemesh.review_identity import command_snapshot


@pytest.fixture
def ledger(tmp_path):
    store = Store(tmp_path / 'state.db')
    store.migrate()
    store.upsert_task('work', source='github', source_id='1')
    yield store
    store.close()


def inputs(role='IMPLEMENT', **changes):
    return replace(OperationInputs(
        task_id='1', repository='org/repo', baseline_sha='a' * 40,
        contract_digest='b' * 64, workload_digest='c' * 64, role=role,
        candidate_sha=None, plan_digest=None, challenge_digest=None, approval_digest=None,
    ), **changes)


def reserve(store, current=None, provider='first', claim=None):
    return reserve_attempt(store, current or inputs(), claim_id=claim,
                           command=command_snapshot(provider, [provider, '--synthetic']))


def test_existing_ledger_indexes_provider_audit_without_changing_history(ledger):
    first = reserve(ledger)
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='synthetic failure')
    ledger.conn.executescript(
        "DROP INDEX IF EXISTS audit_events_by_type;"
        "DELETE FROM schema_migrations WHERE version >= 10;"
        "DELETE FROM migration_audit WHERE version >= 10;"
    )
    ledger.conn.executemany(
        "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
        ((f"noise-{i}", "queue.synthetic", "{}", i) for i in range(200)),
    )
    ledger.conn.commit()
    query = "SELECT rowid, payload FROM audit_events WHERE event_type=? ORDER BY rowid"
    before = ledger.conn.execute(query, ("provider.operation",)).fetchall()

    ledger.migrate()
    ledger.migrate()

    plan = ledger.conn.execute("EXPLAIN QUERY PLAN " + query, ("provider.operation",)).fetchall()
    assert any("audit_events_by_type" in row["detail"] for row in plan)
    assert ledger.conn.execute(query, ("provider.operation",)).fetchall() == before
    assert reserve(ledger).attempt == 2

def test_unknown_intent_blocks_after_reopen_and_provider_change(ledger):
    first = reserve(ledger)
    assert first.attempt == 1
    other = Store(ledger.db_path)
    try:
        with pytest.raises(OperationRefusal, match='operation_unknown'):
            reserve(other, provider='fallback')
        assert other.conn.execute('SELECT COUNT(*) FROM executions').fetchone()[0] == 1
    finally:
        other.close()


def test_two_failed_attempts_exhaust_even_with_identity_changes(ledger):
    first = reserve(ledger)
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='synthetic failure')
    second = reserve(ledger, provider='fallback')
    assert second.operation_digest == first.operation_digest and second.attempt == 2
    finish_attempt(ledger, second, ExecutionStatus.FAILED, result='synthetic failure')
    with pytest.raises(OperationRefusal, match='operation_exhausted'):
        reserve(ledger, provider='third')
    assert ledger.conn.execute('SELECT COUNT(*) FROM executions').fetchone()[0] == 2


@pytest.mark.parametrize('role', ['IMPLEMENT', 'PLANNER', 'CHALLENGER', 'REVIEW_NORMAL', 'REVIEW_ADVERSE'])
def test_success_blocks_duplicate_for_each_logical_role(ledger, role):
    first = reserve(ledger, inputs(role))
    finish_attempt(ledger, first, ExecutionStatus.SUCCEEDED)
    with pytest.raises(OperationRefusal, match='operation_completed'):
        reserve(ledger, inputs(role), provider='fallback')


def test_prior_candidate_allows_review_retry_but_new_candidate_prevents_it(ledger):
    old = 'd' * 40
    ledger.add_candidate('1', old, 'old-provider', True)
    current = inputs('REVIEW_NORMAL', candidate_sha=old)
    first = reserve(ledger, current)
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='unavailable')
    second = reserve(ledger, current, provider='fallback')
    assert second.attempt == 2
    finish_attempt(ledger, second, ExecutionStatus.FAILED, result='unavailable')
    ledger.add_candidate('1', 'e' * 40, 'fallback', True)
    with pytest.raises(OperationRefusal, match='operation_candidate_recorded'):
        reserve(ledger, current)


def test_candidate_before_terminal_receipt_is_not_replaced(ledger):
    first = reserve(ledger)
    ledger.add_candidate('1', 'd' * 40, 'first', True)
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='interrupted after candidate')
    with pytest.raises(OperationRefusal, match='operation_candidate_recorded'):
        reserve(ledger)


@pytest.mark.parametrize('field', ['candidate_sha', 'plan_digest', 'challenge_digest', 'approval_digest'])
def test_input_mutation_does_not_mint_an_operation(ledger, field):
    first = reserve(ledger)
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='unavailable')
    changed = replace(inputs(), **{field: 'd' * (40 if field == 'candidate_sha' else 64)})
    with pytest.raises(OperationRefusal, match='operation_input_authorization_required'):
        reserve(ledger, changed)


def test_normal_and_adverse_review_are_distinct_required_operations(ledger):
    normal = reserve(ledger, inputs('REVIEW_NORMAL'))
    finish_attempt(ledger, normal, ExecutionStatus.SUCCEEDED)
    adverse = reserve(ledger, inputs('REVIEW_ADVERSE'))
    assert normal.operation_digest != adverse.operation_digest and adverse.attempt == 1


@pytest.mark.parametrize('corruption', ['duplicate', 'invalid_json', 'duplicate_key', 'digest', 'execution', 'scope'])
def test_corrupt_or_duplicate_history_cannot_disappear_on_reopen(ledger, corruption):
    first = reserve(ledger)
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='unavailable')
    row = ledger.conn.execute("SELECT * FROM audit_events WHERE event_type='provider.operation' ORDER BY rowid LIMIT 1").fetchone()
    payload = json.loads(row['payload'])
    if corruption == 'duplicate':
        ledger.add_audit_event('provider.operation', payload)
    elif corruption == 'invalid_json':
        ledger.conn.execute('UPDATE audit_events SET payload=? WHERE id=?', ('{', row['id']))
    elif corruption == 'duplicate_key':
        ledger.conn.execute('UPDATE audit_events SET payload=? WHERE id=?', (row['payload'][:-1] + ',"version":1}', row['id']))
    elif corruption == 'execution':
        ledger.conn.execute('UPDATE executions SET actor=? WHERE id=?', ('wrong', first.execution_id))
    else:
        payload['digest' if corruption == 'digest' else 'task_id'] = 'wrong'
        ledger.conn.execute('UPDATE audit_events SET payload=? WHERE id=?', (json.dumps(payload), row['id']))
    ledger.conn.commit()
    with pytest.raises(OperationRefusal):
        reserve(ledger, provider='fallback')


def test_terminal_receipt_is_idempotent_but_conflicting_outcome_refused(ledger):
    first = reserve(ledger)
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='unavailable')
    before = ledger.conn.execute('SELECT COUNT(*) FROM audit_events').fetchone()[0]
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='unavailable')
    assert ledger.conn.execute('SELECT COUNT(*) FROM audit_events').fetchone()[0] == before
    with pytest.raises(OperationRefusal, match='operation_terminal_conflict'):
        finish_attempt(ledger, first, ExecutionStatus.SUCCEEDED)


def test_process_identity_bound_once_and_unknown_cleanup_never_retries(ledger):
    first = reserve(ledger)
    identity = dict(pid=12345, process_create_time=123.0, boot_id='synthetic-boot', executable='/synthetic/provider')
    bind_process(ledger, first, **identity)
    bind_process(ledger, first, **identity)
    with pytest.raises(OperationRefusal, match='operation_process_conflict'):
        bind_process(ledger, first, **{**identity, 'pid': 54321})
    finish_attempt(ledger, first, ExecutionStatus.UNKNOWN, result='cleanup unconfirmed')
    with pytest.raises(OperationRefusal, match='operation_unknown'):
        reserve(ledger)


@pytest.mark.parametrize('boundary', ['intent', 'terminal', 'process'])
def test_interrupted_receipt_write_rolls_back_its_execution_changes(ledger, monkeypatch, boundary):
    import stagemesh.provider_operations as operations
    first = None if boundary == 'intent' else reserve(ledger)
    before = [tuple(row) for row in ledger.conn.execute('SELECT * FROM executions')]
    original = operations._append
    def cut(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('receipt commit cut')
    monkeypatch.setattr(operations, '_append', cut)
    with pytest.raises(OSError, match='receipt commit cut'):
        if boundary == 'intent':
            reserve(ledger)
        elif boundary == 'terminal':
            finish_attempt(ledger, first, ExecutionStatus.FAILED, result='unavailable')
        else:
            bind_process(ledger, first, pid=1234, process_create_time=123.0, boot_id='synthetic', executable='/synthetic/provider')
    other = Store(ledger.db_path)
    try:
        assert [tuple(row) for row in other.conn.execute('SELECT * FROM executions')] == before
        monkeypatch.undo()
        if first:
            with pytest.raises(OperationRefusal, match='operation_unknown'):
                reserve(other)
        else:
            assert reserve(other).attempt == 1
    finally:
        other.close()


def test_concurrent_reservations_start_only_one_operation(ledger):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    barrier = Barrier(2)
    def contender(provider):
        store = Store(ledger.db_path)
        try:
            barrier.wait(timeout=5)
            try:
                return reserve(store, provider=provider)
            except OperationRefusal as exc:
                return exc.code
        finally:
            store.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(contender, ('first', 'second')))
    assert sum(not isinstance(item, str) for item in results) == 1
    assert 'operation_unknown' in results
    assert ledger.conn.execute('SELECT COUNT(*) FROM executions').fetchone()[0] == 1


@pytest.mark.parametrize('field,value', [('role','provider_retry_3'), ('workload_digest','bad'), ('baseline_sha','x'), ('repository','Org/Repo')])
def test_invalid_role_or_authority_never_reserves_an_attempt(ledger, field, value):
    with pytest.raises(OperationRefusal, match='operation_inputs_invalid'):
        reserve(ledger, replace(inputs(), **{field:value}))
    assert ledger.conn.execute('SELECT COUNT(*) FROM executions').fetchone()[0] == 0


@pytest.mark.parametrize('field,value', [('baseline_sha','e'*40), ('contract_digest','f'*64), ('workload_digest',None), ('repository','other/repo')])
def test_changed_authority_cannot_bypass_unknown_predecessor(ledger, field, value):
    reserve(ledger)
    with pytest.raises(OperationRefusal, match='operation_input_authorization_required'):
        reserve(ledger, replace(inputs(), **{field:value}))
    assert ledger.conn.execute('SELECT COUNT(*) FROM executions').fetchone()[0] == 1


def test_new_candidate_in_terminal_receipt_alone_prevents_replacement(ledger):
    first = reserve(ledger)
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='candidate publication cut', candidate_sha='d'*40)
    with pytest.raises(OperationRefusal, match='operation_candidate_recorded'):
        reserve(ledger)


def test_foreign_inactive_and_noncanonical_claims_are_rejected(ledger):
    ledger.upsert_task('other', source='github', source_id='2')
    foreign = ledger.acquire_claim('2', 'other-worker')
    claim = ledger.acquire_claim('1', 'worker')
    for invalid in (foreign, ' '+claim, 'missing'):
        with pytest.raises(OperationRefusal, match='operation_claim_invalid'):
            reserve(ledger, claim=invalid)
    ledger.conn.execute('UPDATE claims SET active=0 WHERE id=?', (claim,))
    ledger.conn.commit()
    with pytest.raises(OperationRefusal, match='operation_claim_invalid'):
        reserve(ledger, claim=claim)
    assert ledger.conn.execute('SELECT COUNT(*) FROM executions').fetchone()[0] == 0


def test_noncanonical_provider_is_rejected_without_poisoning_history(ledger):
    with pytest.raises(OperationRefusal, match='operation_command_invalid'):
        reserve(ledger, provider=' first ')
    assert reserve(ledger).attempt == 1


def test_unknown_cleanup_stays_in_running_ownership_scan(ledger):
    claim = ledger.acquire_claim('1', 'worker')
    first = reserve(ledger, claim=claim)
    bind_process(ledger, first, pid=1234, process_create_time=123.0, boot_id='synthetic', executable='/synthetic/provider')
    finish_attempt(ledger, first, ExecutionStatus.UNKNOWN, result='cleanup unconfirmed')
    running = list(ledger.running_executions())
    assert len(running) == 1 and running[0]['id'] == first.execution_id
    assert running[0]['process_create_time'] is None
    assert ledger.conn.execute('SELECT active FROM claims WHERE id=?', (claim,)).fetchone()[0] == 1
    assert ledger.acquire_claim('1', 'replacement') is None
    with pytest.raises(OperationRefusal, match='operation_unknown'):
        reserve(ledger)


def repair_allowance(store, candidate):
    from stagemesh.domain import Stage
    store.advance_task('1', Stage.IMPLEMENT)
    remediation = store.add_task_remediation('1', 'REVIEW', candidate)
    retry = store.add_audit_event('task.remediation_queued', {
        'task_id':'1', 'candidate_sha':candidate, 'stage':'REVIEW',
        'finding_count':1, 'remediation_id':remediation, 'budget_epoch':0,
    })
    store.bind_task_remediation_retry(remediation, retry)
    return store.acquire_claim('1', 'repair-worker')


def test_recorded_candidate_repair_uses_one_authorization_and_new_bounded_operation(ledger):
    old = reserve(ledger)
    ledger.add_candidate('1', 'd'*40, 'first', True)
    finish_attempt(ledger, old, ExecutionStatus.SUCCEEDED, candidate_sha='d'*40)
    claim = repair_allowance(ledger, 'd'*40)
    current = inputs(candidate_sha='d'*40)
    first = reserve(ledger, current, claim=claim)
    assert first.attempt == 1 and first.operation_digest != old.operation_digest
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='provider unavailable')
    reopened = Store(ledger.db_path)
    try:
        second = reserve(reopened, current, provider='fallback', claim=claim)
        assert second.attempt == 2 and second.operation_digest == first.operation_digest
        finish_attempt(reopened, second, ExecutionStatus.FAILED, result='provider unavailable')
        with pytest.raises(OperationRefusal, match='operation_exhausted'):
            reserve(reopened, current, provider='third', claim=claim)
        assert reopened.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='provider.operation_authorized'").fetchone()[0] == 1
    finally:
        reopened.close()


@pytest.mark.parametrize('mutation', ['no_allowance', 'wrong_candidate', 'changed_plan', 'unknown_predecessor', 'failed_predecessor'])
def test_repair_authorization_requires_exact_consumed_allowance_and_successful_predecessor(ledger, mutation):
    old = reserve(ledger)
    ledger.add_candidate('1', 'd'*40, 'first', True)
    if mutation != 'unknown_predecessor':
        finish_attempt(ledger, old, ExecutionStatus.FAILED if mutation == 'failed_predecessor' else ExecutionStatus.SUCCEEDED,
                       result='failed' if mutation == 'failed_predecessor' else None, candidate_sha='d'*40)
    # An unresolved dispatch cannot even advance the task to acquire a repair claim.
    claim = None if mutation in {'no_allowance', 'unknown_predecessor'} else repair_allowance(ledger, 'e'*40 if mutation == 'wrong_candidate' else 'd'*40)
    current = inputs(candidate_sha='d'*40, plan_digest='e'*64 if mutation == 'changed_plan' else None)
    with pytest.raises(OperationRefusal, match='operation_input_authorization_required'):
        reserve(ledger, current, claim=claim)
    assert ledger.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='provider.operation_authorized'").fetchone()[0] == 0


def test_foreign_repair_allowance_cannot_authenticate_a_rehashed_operation(ledger):
    import stagemesh.provider_operations as operations
    old = reserve(ledger)
    ledger.add_candidate('1', 'd'*40, 'first', True)
    finish_attempt(ledger, old, ExecutionStatus.SUCCEEDED, candidate_sha='d'*40)
    claim = repair_allowance(ledger, 'd'*40)
    reserve(ledger, inputs(candidate_sha='d'*40), claim=claim)
    ledger.upsert_task('foreign', source='github', source_id='2')
    remediation = ledger.add_task_remediation('2', 'REVIEW', 'e'*40)
    retry = ledger.add_audit_event('task.remediation_queued', {'task_id':'2','candidate_sha':'e'*40,'stage':'REVIEW',
        'remediation_id':remediation,'budget_epoch':0,'finding_count':1})
    ledger.bind_task_remediation_retry(remediation, retry)
    foreign_claim = ledger.acquire_claim('2', 'foreign-worker')
    foreign = OperationInputs('2','org/repo','a'*40,'b'*64,'c'*64,'IMPLEMENT','e'*40,None,None,None)
    ledger.add_candidate('2', 'e'*40, 'foreign', True)
    allowance = operations._repair_allowance(ledger, foreign, foreign_claim)
    authrow = ledger.conn.execute('SELECT * FROM audit_events WHERE event_type=?', (operations.AUTH_EVENT,)).fetchone()
    authorization = json.loads(authrow['payload'])
    authorization.update(task_id='2', claim_id=foreign_claim, allowance=allowance)
    authorization['receipt_digest'] = operations._digest({key:value for key,value in authorization.items() if key!='receipt_digest'})
    ledger.conn.execute('UPDATE audit_events SET payload=? WHERE id=?', (json.dumps(authorization),authrow['id']))
    intentrow = ledger.conn.execute('SELECT * FROM audit_events WHERE event_type=? ORDER BY rowid DESC LIMIT 1', (operations.EVENT,)).fetchone()
    intent = json.loads(intentrow['payload'])
    intent['inputs']['authorization_digest'] = authorization['receipt_digest']
    intent['operation_digest'] = operations._input(intent['inputs']).operation_digest
    intent['digest'] = operations._digest({key:value for key,value in intent.items() if key!='digest'})
    ledger.conn.execute('UPDATE audit_events SET payload=? WHERE id=?', (json.dumps(intent),intentrow['id']))
    ledger.conn.commit()
    with pytest.raises(OperationRefusal):
        reserve(ledger, inputs(candidate_sha='d'*40), claim=claim)


def reviewed_repair(store, *, outcome=ExecutionStatus.SUCCEEDED, review_started=True, review_candidate=None):
    first = reserve(store)
    store.add_candidate('1', 'd'*40, 'first', True)
    finish_attempt(store, first, ExecutionStatus.SUCCEEDED, candidate_sha='d'*40)
    for role in ('REVIEW_NORMAL', 'REVIEW_ADVERSE'):
        reviewed = reserve(store, inputs(role, candidate_sha='d'*40), provider=role)
        if review_started:
            finish_attempt(store, reviewed, ExecutionStatus.SUCCEEDED, candidate_sha=review_candidate)
        else:
            from stagemesh.provider_operations import cancel_unstarted
            cancel_unstarted(store, reviewed, result='provider_unavailable')
    claim = repair_allowance(store, 'd'*40)
    repaired = reserve(store, inputs(candidate_sha='d'*40), claim=claim)
    if outcome is not None:
        if outcome == ExecutionStatus.SUCCEEDED:
            store.add_candidate('1', 'e'*40, 'first', True)
        finish_attempt(store, repaired, outcome, candidate_sha='e'*40 if outcome == ExecutionStatus.SUCCEEDED else None,
                       result=None if outcome == ExecutionStatus.SUCCEEDED else 'synthetic repair failure')
    return repaired


@pytest.mark.parametrize('review_started', [True, False])
def test_repaired_candidate_reviews_share_existing_repair_and_keep_each_role_budget(ledger, review_started):
    reviewed_repair(ledger, review_started=review_started)
    for role in ('REVIEW_NORMAL', 'REVIEW_ADVERSE'):
        current = inputs(role, candidate_sha='e'*40)
        first = reserve(ledger, current, provider='reviewer')
        finish_attempt(ledger, first, ExecutionStatus.FAILED, result='unavailable')
        reopened = Store(ledger.db_path)
        try:
            second = reserve(reopened, current, provider='fallback')
            assert second.operation_digest == first.operation_digest and second.attempt == 2
            finish_attempt(reopened, second, ExecutionStatus.SUCCEEDED)
            with pytest.raises(OperationRefusal, match='operation_completed'):
                reserve(reopened, current, provider='third')
        finally:
            reopened.close()
    assert ledger.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='provider.operation_authorized'").fetchone()[0] == 1
    assert ledger.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='provider.review_repair_authorized'").fetchone()[0] == 2
    assert ledger.conn.execute('SELECT COUNT(*) FROM task_remediations').fetchone()[0] == 1


def test_review_repair_refuses_predecessor_terminal_for_different_candidate(ledger):
    reviewed_repair(ledger, review_candidate='f'*40)
    with pytest.raises(OperationRefusal, match='operation_input_authorization_required'):
        reserve(ledger, inputs('REVIEW_NORMAL', candidate_sha='e'*40), provider='reviewer')


@pytest.mark.parametrize('outcome', [None, ExecutionStatus.FAILED, ExecutionStatus.UNKNOWN])
def test_review_new_candidate_requires_proven_successful_repair(ledger, outcome):
    reviewed_repair(ledger, outcome=outcome)
    ledger.add_candidate('1', 'e'*40, 'unproven', True)
    with pytest.raises(OperationRefusal, match='operation_input_authorization_required'):
        reserve(ledger, inputs('REVIEW_NORMAL', candidate_sha='e'*40), provider='reviewer')
    assert ledger.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='provider.review_repair_authorized'").fetchone()[0] == 0


@pytest.mark.parametrize('change', ['plan', 'candidate', 'repository', 'old_candidate'])
def test_review_repair_authorization_does_not_allow_unrelated_input_changes(ledger, change):
    reviewed_repair(ledger)
    current = inputs('REVIEW_NORMAL', candidate_sha='e'*40)
    reviewed = reserve(ledger, current, provider='reviewer')
    finish_attempt(ledger, reviewed, ExecutionStatus.FAILED, result='unavailable')
    changes = {'plan': {'plan_digest':'f'*64}, 'candidate': {'candidate_sha':'f'*40},
               'repository': {'repository':'org/other'}, 'old_candidate': {'candidate_sha':'d'*40}}
    with pytest.raises(OperationRefusal):
        reserve(ledger, replace(current, **changes[change]), provider='fallback')


def test_cut_after_review_authorization_before_intent_rolls_back_both(ledger, monkeypatch):
    import stagemesh.provider_operations as operations
    reviewed_repair(ledger)
    append = operations._append
    def cut(*args, **kwargs):
        if args[1] == 'intent':
            raise RuntimeError('synthetic intent cut')
        return append(*args, **kwargs)
    monkeypatch.setattr(operations, '_append', cut)
    with pytest.raises(RuntimeError, match='synthetic intent cut'):
        reserve(ledger, inputs('REVIEW_NORMAL', candidate_sha='e'*40), provider='reviewer')
    assert ledger.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='provider.review_repair_authorized'").fetchone()[0] == 0
    monkeypatch.setattr(operations, '_append', append)
    first = reserve(ledger, inputs('REVIEW_NORMAL', candidate_sha='e'*40), provider='reviewer')
    assert first.attempt == 1


@pytest.mark.parametrize('corruption', ['duplicate', 'foreign_task', 'parent_authorization', 'terminal'])
def test_review_authorization_replay_rejects_corruption_even_with_rehashed_receipt(ledger, corruption):
    import stagemesh.provider_operations as operations
    from stagemesh.provider_review_operations import REPAIR_EVENT
    reviewed_repair(ledger)
    current = inputs('REVIEW_NORMAL', candidate_sha='e'*40)
    first = reserve(ledger, current, provider='reviewer')
    finish_attempt(ledger, first, ExecutionStatus.FAILED, result='unavailable')
    row = ledger.conn.execute('SELECT * FROM audit_events WHERE event_type=?', (REPAIR_EVENT,)).fetchone()
    value = json.loads(row['payload'])
    if corruption == 'duplicate':
        ledger.add_audit_event(REPAIR_EVENT, value)
    else:
        field = {'foreign_task':'task_id', 'parent_authorization':'implementation_authorization', 'terminal':'implementation_terminal'}[corruption]
        value[field] = '2' if corruption == 'foreign_task' else 'f'*64
        value['receipt_digest'] = operations._digest({key: val for key, val in value.items() if key != 'receipt_digest'})
        ledger.conn.execute('UPDATE audit_events SET payload=? WHERE id=?', (json.dumps(value),row['id']))
        ledger.conn.commit()
    with pytest.raises(OperationRefusal):
        reserve(ledger, current, provider='fallback')


@pytest.mark.parametrize('proof', ['valid', 'missing_approval', 'wrong_approval', 'approval_before_reset', 'missing_advance', 'missing_handoff'])
def test_approved_baseline_restart_reopens_delivery_roles(ledger, monkeypatch, proof):
    from stagemesh import provider_operations as operations

    old_candidate, new_candidate = 'd' * 40, 'e' * 40
    old = inputs(workload_digest=None)
    original = reserve(ledger, old)
    ledger.add_candidate('1', old_candidate, 'first', True)
    finish_attempt(ledger, original, ExecutionStatus.SUCCEEDED, candidate_sha=old_candidate)
    for role in ('REVIEW_NORMAL', 'REVIEW_ADVERSE'):
        prior = reserve(ledger, replace(old, role=role, candidate_sha=old_candidate), provider='reviewer')
        finish_attempt(ledger, prior, ExecutionStatus.FAILED, candidate_sha=old_candidate)

    approval = {
        'version': 2, 'task_id': '1', 'receipt_id': 'approval-restart',
        'approver_id': 'github:owner', 'authority_id': 'project-owner:org/repo',
        'authority_hash': 'f' * 64, 'decision': 'approve',
        'baseline_sha': '9' * 40, 'contract_hash': old.contract_digest,
        'planning_spec_hash': '8' * 64, 'planning_challenge_hash': '7' * 64,
    }
    current = replace(old, baseline_sha=approval['baseline_sha'],
                      plan_digest=approval['planning_spec_hash'],
                      challenge_digest=approval['planning_challenge_hash'],
                      approval_digest=operations._digest(approval))
    if proof == 'approval_before_reset':
        ledger.record_planning_approval(approval)
    if proof != 'missing_advance':
        ledger.advance_task_baseline('1', current.baseline_sha, {
            'task_id': '1', 'old_baseline': old.baseline_sha, 'new_baseline': current.baseline_sha,
            'operator_action': 'ADVANCE_BASELINE', 'worktree_reset': True,
            'superseded_candidates': [old_candidate],
        })
    if proof not in {'missing_approval', 'approval_before_reset'}:
        ledger.record_planning_approval(
            {**approval, 'planning_challenge_hash': '6' * 64} if proof == 'wrong_approval' else approval
        )
    # The live accountable approval gate is tested separately; this fixture tests durable replay.
    monkeypatch.setattr(operations, '_require_selected_actor_approval', lambda *args: None)

    if proof not in {'valid', 'missing_handoff'}:
        with pytest.raises(OperationRefusal, match='operation_input_authorization_required'):
            reserve(ledger, current)
        return

    with pytest.raises(OperationRefusal, match='operation_input_authorization_required'):
        reserve(ledger, replace(current, candidate_sha=old_candidate))
    restarted = reserve(ledger, current)
    assert restarted.attempt == 1
    ledger.add_candidate('1', new_candidate, 'first', proof != 'missing_handoff')
    finish_attempt(ledger, restarted, ExecutionStatus.SUCCEEDED, candidate_sha=new_candidate)
    if proof == 'missing_handoff':
        with pytest.raises(OperationRefusal, match='operation_input_authorization_required'):
            reserve(ledger, replace(current, role='REVIEW_NORMAL', candidate_sha=new_candidate), provider='reviewer')
        return
    for role in ('REVIEW_NORMAL', 'REVIEW_ADVERSE'):
        review = reserve(ledger, replace(current, role=role, candidate_sha=new_candidate), provider='reviewer')
        assert review.attempt == 1
        finish_attempt(ledger, review, ExecutionStatus.SUCCEEDED, candidate_sha=new_candidate)
    with pytest.raises(OperationRefusal, match='operation_candidate_recorded'):
        reserve(ledger, current)
    assert len([row for row in operations._history(ledger) if row['event'] == 'intent']) == 6

    with ledger.conn:
        ledger.conn.execute("DELETE FROM audit_events WHERE event_type='planning_approval_recorded'")
    ledger.record_planning_approval(approval)
    with pytest.raises(OperationRefusal, match='operation_history_invalid'):
        operations._history(ledger)
