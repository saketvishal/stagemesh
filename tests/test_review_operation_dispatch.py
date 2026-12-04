"""Synthetic review processes share durable budgets across fallback and roles."""
import json

import pytest
from test_provider_acceptance import _dispatch_receipt
from test_provider_pool import IMPLEMENT, REVIEW, TASK, Rig

from stagemesh import provider_operations, provider_review_operations, providers
from stagemesh.config import AdverseReviewPolicy
from stagemesh.review import Reviewer
from stagemesh.review_identity import command_snapshot, implementation_identity


def review_rig(*args, **kwargs):
    return Rig(*args, distinct_executables=True, **kwargs)


def bind_review_inputs(monkeypatch, rig):
    def current(store, project, task, candidate, role):
        bound = store.contract_binding(task, candidate) or store.task_contract(task)
        return provider_operations.OperationInputs(task,'org/repo',rig.base,bound['digest'],'c'*64,
                                                   role,candidate,None,None,None)
    monkeypatch.setattr(provider_review_operations, 'current_review_inputs', current)
    for adapter in rig.pool.adapters.values():
        _dispatch_receipt(rig.store, adapter)


def events(store, event='provider.operation'):
    return [json.loads(row[0]) for row in store.conn.execute('SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid', (event,))]


@pytest.mark.parametrize("evidence", [
    "matched", "response_changed", "missing", "shared_account", "shared_executable", "authority_changed", "candidate_changed",
])
def test_owned_review_publication_binds_exact_response_and_independent_account(tmp_path, evidence):
    from contextlib import closing
    from dataclasses import replace

    from stagemesh import provider_identity_receipts as identity
    from stagemesh.domain import ExecutionStatus, ProcessIdentity
    from stagemesh.persistence import Store
    from stagemesh.review_identity import record_implementation_identity

    metadata = {"command_fingerprint": "1" * 64, "startup_digest": "2" * 64, "readiness_digest": "3" * 64}
    implementation = identity.CanonicalIdentity(*("4" * 64 for _ in range(6)))
    reviewer = identity.CanonicalIdentity(*("5" * 64 for _ in range(6)))
    if evidence == "shared_account":
        reviewer = replace(reviewer, account=implementation.account)
    implement_command = command_snapshot("builder", ("builder",))
    review_command = command_snapshot("reviewer", ("reviewer",))
    baseline, candidate = "a" * 40, "b" * 40
    inputs = provider_operations.OperationInputs(
        "1", "org/repo", baseline, "c" * 64, "d" * 64, "IMPLEMENT", None, None, None, None,
    )

    def bind_owned_child(store, intent, pid, name):
        identity.record_command_readiness(store, intent, **metadata)
        executable = str(tmp_path / name)
        provider_operations.bind_process(
            store, intent, pid=pid, process_create_time=1.0, boot_id="synthetic", executable=executable,
        )
        return ProcessIdentity(pid, 1.0, "synthetic", executable)

    with closing(Store(tmp_path / "provider-review.db")) as store:
        store.migrate()
        store.upsert_task("work", source="github", source_id="1")
        implementation_intent = provider_operations.reserve_attempt(
            store, inputs, claim_id=None, command=implement_command,
        )
        child = bind_owned_child(store, implementation_intent, 101, "builder")
        identity.qualify_owned_child(store, implementation_intent, child, implementation, implementation, **metadata)
        store.add_candidate("1", candidate, "builder", True)
        provider_operations.finish_attempt(store, implementation_intent, ExecutionStatus.SUCCEEDED, candidate_sha=candidate)
        record_implementation_identity(store, "1", candidate, implementation_intent.execution_id, implement_command)
        token = provider_review_operations.enter_review(store, tmp_path, "1", candidate, "normal")
        try:
            intent = provider_operations.reserve_attempt(
                store, replace(inputs, role="REVIEW_NORMAL", candidate_sha=candidate),
                claim_id=None, command=review_command,
            )
            provider_review_operations._current.get().pending = intent
            child = bind_owned_child(store, intent, 102, "builder" if evidence == "shared_executable" else "reviewer")
            provider_review_operations.note_review_cleanup()
            if evidence in {"shared_account", "shared_executable"}:
                with pytest.raises(provider_operations.OperationRefusal, match="operation_review_not_independent"):
                    identity.qualify_owned_child(store, intent, child, reviewer, reviewer, **metadata)
                provider_review_operations.finish_review(success=False, reason="operation_review_not_independent")
                return
            qualification = identity.qualify_owned_child(store, intent, child, reviewer, reviewer, **metadata)
            valid = True

            def revalidate() -> None:
                if not valid:
                    raise provider_operations.OperationRefusal("provider_qualification_review_turn_invalid")
                assert identity.require_qualified_child(store, intent, child, reviewer, reviewer, **metadata) == qualification

            if evidence != "missing":
                provider_review_operations.note_exact_review_turn(
                    provider_review_operations.ExactReviewTurn(
                        intent.intent_digest, candidate, "REVIEW_NORMAL", qualification["receipt_digest"],
                        "e" * 64, "f" * 64,
                    ),
                    revalidate=revalidate,
                )
            valid = evidence != "authority_changed"
            if evidence == "candidate_changed":
                store.add_candidate("1", "9" * 40, "builder", True)
            published = []
            digest = ("9" if evidence == "response_changed" else "f") * 64
            if evidence == "matched":
                provider_review_operations.finish_review(
                    success=True, response_digest=digest, publish=lambda: published.append(candidate),
                )
                assert published == [candidate]
                assert events(store, "provider.exact_review_result")[0]["response_digest"] == digest
            else:
                with pytest.raises(provider_operations.OperationRefusal, match="provider_qualification_review_"):
                    provider_review_operations.finish_review(
                        success=True, response_digest=digest, publish=lambda: published.append(candidate),
                    )
                assert published == []
                assert events(store, "provider.exact_review_result") == []
                provider_review_operations.finish_review(success=False, reason="provider_qualification_review_turn_invalid")
        finally:
            provider_review_operations.leave_review(token)


@pytest.mark.parametrize('role', ['normal', 'adverse'])
def test_governed_review_requires_own_stage_readiness_before_intent(tmp_path, monkeypatch, role):
    from stagemesh.provider_operations import OperationRefusal

    rig = review_rig(tmp_path, {'impl': 'ok', 'reviewer': 'ok'}, pools={IMPLEMENT: ('impl',), REVIEW: ('reviewer',)})
    try:
        rig.tick(3)
        candidate = rig.store.latest_candidate(TASK)['sha']
        bind_review_inputs(monkeypatch, rig)
        adapter = rig.pool.adapters['reviewer']
        _dispatch_receipt(rig.store, adapter, review_checked=False)
        token = provider_review_operations.enter_review(rig.store, rig.project, TASK, candidate, role)
        try:
            with pytest.raises(OperationRefusal, match='provider_qualification_stage_unproven'):
                provider_review_operations.reserve_review(rig.store, rig.project, TASK, candidate,
                    command_snapshot(adapter.name, adapter.command), adapter=adapter)
            assert events(rig.store) == []
        finally:
            provider_review_operations.leave_review(token)
    finally:
        rig.store.close()


@pytest.mark.parametrize("conflict", ["provider", "command", "unverified_implementation"])
def test_governed_review_refuses_unverified_independence_before_reservation(tmp_path, monkeypatch, conflict):
    rig = review_rig(tmp_path, {"impl": "ok", "reviewer": "ok"}, pools={IMPLEMENT: ("impl",), REVIEW: ("reviewer",)})
    try:
        rig.tick(3)
        candidate = rig.store.latest_candidate(TASK)["sha"]
        identity = implementation_identity(rig.store, TASK, candidate)
        assert identity is not None
        bind_review_inputs(monkeypatch, rig)
        reviewer = command_snapshot("reviewer", ("synthetic-review",))
        code = "operation_review_not_independent"
        if conflict == "provider":
            reviewer["provider"] = identity["provider"].upper()
        elif conflict == "command":
            reviewer["alias_digests"].extend(identity["alias_digests"])
        else:
            rig.store.conn.execute("DELETE FROM audit_events WHERE event_type='candidate.implementation_identity'")
            code = "operation_review_identity_unverified"
        token = provider_review_operations.enter_review(rig.store, rig.project, TASK, candidate, "normal")
        try:
            with pytest.raises(provider_operations.OperationRefusal, match=code):
                provider_review_operations.reserve_review(rig.store, rig.project, TASK, candidate, reviewer)
            assert events(rig.store) == []
        finally:
            provider_review_operations.leave_review(token)
    finally:
        rig.store.close()


def test_review_fallback_shares_two_starts_and_preserves_original_candidate(tmp_path, monkeypatch):
    rig = review_rig(tmp_path, {'impl':'ok','r1':'review-rate-limit','r2':'review-rate-limit','r3':'ok'},
              pools={IMPLEMENT:('impl',), REVIEW:('r1','r2','r3')})
    bind_review_inputs(monkeypatch, rig)
    try:
        rig.tick(4)
        intents = [row for row in events(rig.store) if row['event']=='intent']
        assert len(intents)==2 and [row['attempt'] for row in intents]==[1,2]
        assert {row['inputs']['role'] for row in intents}=={'REVIEW_NORMAL'}
        assert len({row['operation_digest'] for row in intents})==1
        assert all(row['inputs']['candidate_sha']==rig.store.latest_candidate(TASK)['sha'] for row in intents)
        assert rig.review_payload()['review_verdict']=='REVIEW_INCOMPLETE'
    finally:
        rig.store.close()


def test_malformed_review_is_failed_before_fallback_and_valid_result_terminalizes_once(tmp_path, monkeypatch):
    rig = review_rig(tmp_path, {'impl':'ok','r1':'malformed-review','r2':'ok'},
              pools={IMPLEMENT:('impl',), REVIEW:('r1','r2')})
    bind_review_inputs(monkeypatch, rig)
    try:
        rig.tick(4)
        terminals=[row for row in events(rig.store) if row['event']=='terminal']
        assert [row['status'] for row in terminals]==['FAILED','SUCCEEDED']
        assert rig.review_payload()['review_verdict']=='PASS'
    finally:
        rig.store.close()


def test_normal_and_adverse_review_have_separate_code_owned_operations(tmp_path, monkeypatch):
    rig = review_rig(tmp_path, {'impl':'ok','normal':'ok','adverse':'ok'},
              pools={IMPLEMENT:('impl',), REVIEW:('normal','adverse')})
    bind_review_inputs(monkeypatch, rig)
    rig.coordinator.reviewer=Reviewer(review_pool=rig.pool, require_independent=True, separate_roles=True,
                                     adverse_policy=AdverseReviewPolicy())
    try:
        rig.tick(3)
        candidate = rig.store.latest_candidate(TASK)['sha']
        for _ in range(2):
            rig.coordinator.reviewer.review(rig.store, TASK, candidate, rig.project)
        intents=[row for row in events(rig.store) if row['event']=='intent']
        assert [row['inputs']['role'] for row in intents]==['REVIEW_NORMAL','REVIEW_ADVERSE']
        assert len({row['operation_digest'] for row in intents})==2
        assert [row['attempt'] for row in intents]==[1,1]
        qualifications = events(rig.store, 'provider.dispatch_qualification')
        assert {row['intent_digest'] for row in qualifications} == {row['digest'] for row in intents}
        assert {row['provider'] for row in qualifications} == {'normal', 'adverse'}
        assert all(row['implementation_identity']['provider'] == 'impl' for row in qualifications)
        for row in qualifications:
            proof = row['implementation_identity']
            assert len(proof['executable_origins']) == 1
            assert proof['reviewer_executable'] not in proof['executable_origins'][0]['executables']
            assert proof['account_identity'] == proof['publisher_identity'] == 'NOT_VERIFIED'
        assert all(row['status']=='SUCCEEDED' for row in events(rig.store) if row['event']=='terminal')
    finally:
        rig.store.close()


def test_direct_governed_review_without_code_owned_role_context_cannot_launch(tmp_path, monkeypatch):
    rig=review_rig(tmp_path, {'impl':'ok','reviewer':'ok'}, pools={IMPLEMENT:('impl',),REVIEW:('reviewer',)})
    rig.tick(3)
    bind_review_inputs(monkeypatch,rig)
    candidate=rig.store.latest_candidate(TASK)['sha']
    adapter=rig.pool.adapters['reviewer']
    monkeypatch.setattr(providers,'_launch_provider_process',lambda *args,**kwargs: pytest.fail('unguarded process launch'))
    try:
        response=adapter.review_candidate('Review candidate',rig.project,candidate,store=rig.store,task_id=TASK)
        assert 'operation_review_context_missing' in response
        assert events(rig.store)==[]
    finally:
        rig.store.close()


def test_review_intent_survives_interrupt_before_launch_and_context_is_reset(tmp_path, monkeypatch):
    from stagemesh.queue_control import OperatorStopRequested
    rig=review_rig(tmp_path, {'impl':'ok','reviewer':'ok'},pools={IMPLEMENT:('impl',),REVIEW:('reviewer',)})
    rig.tick(3)
    bind_review_inputs(monkeypatch,rig)
    def cut(*args,**kwargs):
        raise KeyboardInterrupt('after intent')
    monkeypatch.setattr(providers,'_launch_provider_process',cut)
    try:
        with pytest.raises(OperatorStopRequested):
            rig.tick()
        terminal=[row for row in events(rig.store) if row['event']=='terminal']
        assert len(terminal)==1 and terminal[0]['status']=='UNKNOWN'
        assert provider_operations.recovery_problem(rig.store,task_id=TASK)=='operation_unknown'
        assert provider_review_operations._current.get() is None
    finally:
        rig.store.close()


def test_missing_executable_does_not_consume_started_review_budget(tmp_path, monkeypatch):
    rig = review_rig(tmp_path, {'impl':'ok','r1':'ok','r2':'ok'}, pools={IMPLEMENT:('impl',),REVIEW:('r1','r2')})
    rig.tick(3)
    bind_review_inputs(monkeypatch, rig)
    launch = providers._launch_provider_process
    calls = []
    def missing_once(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise FileNotFoundError('synthetic executable disappeared')
        return launch(*args, **kwargs)
    monkeypatch.setattr(providers, '_launch_provider_process', missing_once)
    try:
        rig.tick()
        assert [row['status'] for row in events(rig.store) if row['event']=='terminal'] == ['NOT_STARTED','SUCCEEDED']
        assert rig.review_payload()['review_verdict'] == 'PASS'
    finally:
        rig.store.close()


def test_successful_review_cannot_run_again_with_same_inputs(tmp_path, monkeypatch):
    rig = review_rig(tmp_path, {'impl':'ok','reviewer':'ok'}, pools={IMPLEMENT:('impl',),REVIEW:('reviewer',)})
    bind_review_inputs(monkeypatch, rig)
    try:
        rig.tick(4)
        candidate = rig.store.latest_candidate(TASK)['sha']
        rig.coordinator.reviewer.review(rig.store, TASK, candidate, rig.project)
        assert len([row for row in events(rig.store) if row['event']=='intent']) == 1
        assert 'operation_completed' in rig.review_payload()['review_response']
    finally:
        rig.store.close()


def test_successful_review_evidence_is_owned_by_successful_operation_execution(tmp_path, monkeypatch):
    from stagemesh.objective_delivery import _execution
    rig = review_rig(tmp_path, {'impl':'ok','reviewer':'ok'}, pools={IMPLEMENT:('impl',),REVIEW:('reviewer',)})
    bind_review_inputs(monkeypatch, rig)
    try:
        rig.tick(4)
        evidence = rig.store.conn.execute("SELECT * FROM evidence WHERE kind='REVIEW' ORDER BY rowid DESC LIMIT 1").fetchone()
        owned = _execution(rig.store, evidence, rig.review_payload()['review_provider'])
        intent = next(row for row in events(rig.store) if row['event']=='intent')
        assert owned['id'] == intent['execution_id']
    finally:
        rig.store.close()


@pytest.mark.parametrize('cut', ['before_evidence', 'after_evidence', 'terminal'])
def test_review_publication_failure_rolls_back_success_and_allows_bounded_retry(tmp_path, monkeypatch, cut):
    rig = review_rig(tmp_path, {'impl':'ok','reviewer':'ok'}, pools={IMPLEMENT:('impl',),REVIEW:('reviewer',)})
    rig.tick(3)
    bind_review_inputs(monkeypatch, rig)
    candidate = rig.store.latest_candidate(TASK)['sha']
    add = rig.store.add_evidence
    append = provider_operations._append
    def add_cut(*args, **kwargs):
        if cut == 'before_evidence':
            raise RuntimeError('synthetic publication cut')
        value = add(*args, **kwargs)
        if cut == 'after_evidence':
            raise RuntimeError('synthetic publication cut')
        return value
    def append_cut(*args, **kwargs):
        if cut == 'terminal' and kwargs.get('status') == 'SUCCEEDED':
            raise RuntimeError('synthetic publication cut')
        return append(*args, **kwargs)
    monkeypatch.setattr(rig.store, 'add_evidence', add_cut)
    monkeypatch.setattr(provider_operations, '_append', append_cut)
    try:
        with pytest.raises(RuntimeError, match='synthetic publication cut'):
            rig.coordinator.reviewer.review(rig.store, TASK, candidate, rig.project)
        assert rig.store.conn.execute("SELECT COUNT(*) FROM evidence WHERE kind='REVIEW'").fetchone()[0] == 0
        assert [row['status'] for row in events(rig.store) if row['event']=='terminal'] == ['FAILED']
        monkeypatch.setattr(rig.store, 'add_evidence', add)
        monkeypatch.setattr(provider_operations, '_append', append)
        rig.coordinator.reviewer.review(rig.store, TASK, candidate, rig.project)
        assert rig.review_payload()['review_verdict'] == 'PASS'
        assert [row['attempt'] for row in events(rig.store) if row['event']=='intent'] == [1, 2]
    finally:
        rig.store.close()


def test_unconfirmed_review_child_retains_operation_and_workspace(tmp_path, monkeypatch):
    from stagemesh.queue_control import OperatorStopRequested
    rig = review_rig(tmp_path, {'impl':'ok','reviewer':'ok'}, pools={IMPLEMENT:('impl',),REVIEW:('reviewer',)})
    rig.tick(3)
    bind_review_inputs(monkeypatch, rig)
    children = []
    def unconfirmed(proc, *args, **kwargs):
        children.append(proc)
        raise RuntimeError('synthetic cleanup unknown')
    monkeypatch.setattr(providers, 'communicate_bounded', unconfirmed)
    try:
        with pytest.raises(OperatorStopRequested) as refused:
            rig.tick()
        assert refused.value.retained_workspace is not None
        assert provider_operations.recovery_problem(rig.store, task_id=TASK) == 'operation_unknown'
        intent = next(row for row in events(rig.store) if row['event']=='intent')
        row = rig.store.conn.execute('SELECT * FROM executions WHERE id=?', (intent['execution_id'],)).fetchone()
        assert row['status'] == 'RUNNING' and row['result'] == 'cleanup_incomplete'
        assert provider_review_operations._current.get() is None
    finally:
        for proc in children:
            proc.kill()
            proc.communicate()
        rig.store.close()


@pytest.mark.parametrize('wrapper', ['runtime', 'scoped'])
def test_review_wrappers_cannot_discard_protected_operation_context(tmp_path, monkeypatch, wrapper):
    from stagemesh.autonomy.review_adapter import ScopedReviewAdapter
    from stagemesh.autonomy.supervisor import Supervisor
    from stagemesh.providers import RuntimeReviewAdapter
    rig = review_rig(tmp_path, {'impl':'ok','reviewer':'ok'}, pools={IMPLEMENT:('impl',),REVIEW:('reviewer',)})
    rig.tick(3)
    bind_review_inputs(monkeypatch, rig)
    candidate = rig.store.latest_candidate(TASK)['sha']
    runtime = rig.pool.adapters['reviewer']
    adapter = (RuntimeReviewAdapter(runtime, rig.project, candidate) if wrapper == 'runtime'
               else ScopedReviewAdapter(runtime, Supervisor(rig.store, rig.project)))
    reviewer = Reviewer(adapter=adapter, require_independent=True)
    try:
        reviewer.review(rig.store, TASK, candidate, rig.project)
        assert rig.review_payload()['review_verdict'] == 'PASS'
        reviewer.review(rig.store, TASK, candidate, rig.project)
        assert len([row for row in events(rig.store) if row['event']=='intent']) == 1
        assert 'operation_completed' in rig.review_payload()['review_response']
    finally:
        rig.store.close()


@pytest.mark.parametrize('provider', ['first', 'second'])
def test_reservation_rejects_prior_recorded_implementation_contributor(tmp_path, monkeypatch, provider):
    from contextlib import closing

    from test_distinct_review_roles import recorded_repair_lineage
    from test_provider_operations import inputs

    from stagemesh import provider_review_operations as review_ops
    from stagemesh.provider_operations import OperationRefusal
    from stagemesh.review_identity import command_snapshot

    with closing(recorded_repair_lineage(tmp_path)) as store:
        monkeypatch.setattr(review_ops, 'current_review_inputs', lambda *args: inputs('REVIEW_NORMAL', candidate_sha='e' * 40))
        count = store.conn.execute('SELECT COUNT(*) FROM executions').fetchone()[0]
        token = review_ops.enter_review(store, tmp_path, '1', 'e' * 40, 'normal')
        try:
            with pytest.raises(OperationRefusal, match='operation_review_not_independent'):
                review_ops.reserve_review(store, tmp_path, '1', 'e' * 40, command_snapshot(provider, ['new']))
        finally:
            review_ops.leave_review(token)
        assert store.conn.execute('SELECT COUNT(*) FROM executions').fetchone()[0] == count


@pytest.mark.parametrize('role', ['normal', 'adverse'])
@pytest.mark.parametrize('origin', ['first', 'second', 'repair'])
def test_reservation_rejects_recorded_executable_collision(tmp_path, monkeypatch, role, origin):
    from contextlib import closing
    from types import SimpleNamespace

    from test_distinct_review_roles import recorded_repair_lineage
    from test_provider_operations import inputs

    from stagemesh import config, provider_acceptance
    from stagemesh.provider_operations import OperationRefusal

    with closing(recorded_repair_lineage(tmp_path)) as store:
        monkeypatch.setattr(provider_review_operations, 'current_review_inputs', lambda *args: inputs('REVIEW_NORMAL', candidate_sha='e' * 40))
        monkeypatch.setattr(config, 'load_config', lambda *args: SimpleNamespace(live_acceptance_ttl_seconds=60))
        resolutions = []
        def readiness(*args, **kwargs):
            resolutions.append(True)
            return {'executable': str(tmp_path / (origin + '.exe'))}
        monkeypatch.setattr(provider_acceptance, 'require_dispatch_readiness', readiness)
        before = list(store.conn.iterdump())
        token = provider_review_operations.enter_review(store, tmp_path, '1', 'e' * 40, role)
        try:
            with pytest.raises(OperationRefusal, match='operation_review_not_independent'):
                provider_review_operations.reserve_review(store, tmp_path, '1', 'e' * 40,
                    command_snapshot('different', ['different', '--review-model']))
        finally:
            provider_review_operations.leave_review(token)
        assert resolutions == [True]
        assert list(store.conn.iterdump()) == before
