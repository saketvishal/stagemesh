import pytest
from test_github_task_sources import _store

from stagemesh.persistence import Store
from stagemesh.scheduling import Scheduler
from stagemesh.task_sources import DiscoveredTask, sync_source


@pytest.mark.parametrize('prior_edge', [False, True])
def test_first_pin_is_retained_once_without_requiring_dependency_edge(tmp_path, prior_edge):
    import json
    store = _store(tmp_path)
    try:
        if prior_edge:
            store.upsert_task('spec', source='github', source_id='4')
            sync_source(store, [DiscoveredTask('github', '5', 'work', dependencies=('4',))])
        approved = DiscoveredTask('github', '5', 'work', satisfied_dependencies=(('4', 'a' * 40),))
        sync_source(store, [approved])
        sync_source(store, [approved])
        sync_source(store, [DiscoveredTask('github', '5', 'work')])
        rows = list(store.task_audit_events('task.dependency_satisfied', '5'))
        assert len(rows) == 1
        assert json.loads(rows[0]['payload']) == dict(task_id='5', dependency_task_id='4', kind='approved_merged_spec', commit='a' * 40)
    finally:
        store.close()


def test_pin_retention_and_cache_publication_rollback_together(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.cache_source('github', '5', {'satisfied_dependencies': [dict(task_id='4', kind='approved_merged_spec', commit='a' * 40)]}, 'OPEN')
    original = store.cache_source
    def cut(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('after pin receipt')
    monkeypatch.setattr(store, 'cache_source', cut)
    try:
        with pytest.raises(OSError, match='after pin receipt'):
            sync_source(store, [DiscoveredTask('github', '5', 'work')])
        assert not list(store.task_audit_events('task.dependency_satisfied', '5'))
        assert store.source_state('github', '5')['satisfied_dependencies'][0]['commit'] == 'a' * 40
        monkeypatch.undo()
        sync_source(store, [DiscoveredTask('github', '5', 'work')])
        assert len(list(store.task_audit_events('task.dependency_satisfied', '5'))) == 1
    finally:
        store.close()


@pytest.mark.parametrize('state', ['OPEN', 'CLOSED'])
@pytest.mark.parametrize('abort', [False, True])
def test_source_retirement_preserves_live_claim_and_execution(tmp_path, monkeypatch, state, abort):
    from stagemesh.domain import ExecutionKind, Stage
    store = _store(tmp_path)
    sync_source(store, [DiscoveredTask('github', '249', 'work')])
    store.advance_task('249', Stage.IMPLEMENT)
    claim = store.acquire_claim('249', 'running-worker')
    execution = store.start_execution(task_id='249', claim_id=claim, kind=ExecutionKind.IMPLEMENTATION, actor='running-worker')
    previous_claim = tuple(store.conn.execute('SELECT * FROM claims WHERE id=?', (claim,)).fetchone())
    previous_execution = tuple(store.conn.execute('SELECT * FROM executions WHERE id=?', (execution,)).fetchone())
    original = store.retire_source_task
    def retire(*args, **kwargs):
        result = original(*args, **kwargs)
        if abort:
            raise OSError('cut after retirement')
        return result
    monkeypatch.setattr(store, 'retire_source_task', retire)
    try:
        held = [DiscoveredTask('github', '249', 'work', eligible=False, state=state)]
        if abort:
            with pytest.raises(OSError, match='cut after retirement'):
                sync_source(store, held)
        else:
            sync_source(store, held)
        store.close()
        store = Store(store.db_path)
        assert tuple(store.conn.execute('SELECT * FROM claims WHERE id=?', (claim,)).fetchone()) == previous_claim
        assert tuple(store.conn.execute('SELECT * FROM executions WHERE id=?', (execution,)).fetchone()) == previous_execution
        assert store.acquire_claim('249', 'replacement') is None
        if not abort:
            assert store.get_task('249')['status'] == 'BLOCKED'
            assert not Scheduler(store).decision('249').eligible
            sync_source(store, [DiscoveredTask('github', '249', 'restored')])
            assert store.acquire_claim('249', 'replacement') is None
    finally:
        store.close()


@pytest.mark.parametrize('cut', ['first_cache', 'dependency', 'final_cache'])
def test_interrupted_refresh_preserves_previous_complete_authority_snapshot(tmp_path, monkeypatch, cut):
    store = _store(tmp_path)
    observer = Store(store.db_path)
    store.upsert_task('old prerequisite', source='github', source_id='248')
    old = [DiscoveredTask('github', '249', 'old first', body='old approved pin', dependencies=('248',)),
           DiscoveredTask('github', '250', 'old second', body='old sibling authority')]
    sync_source(store, old)
    def snapshot(connection):
        return {table: [tuple(row) for row in connection.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                for table in ('tasks', 'task_dependencies', 'source_cache', 'audit_events')}
    before = snapshot(observer.conn)
    cache, dependency = store.cache_source, store.add_dependency
    seen = []
    def interrupted_cache(source, source_id, payload, status):
        result = cache(source, source_id, payload, status)
        seen.append(snapshot(observer.conn))
        if (cut == 'first_cache' and len(seen) == 1) or (cut == 'final_cache' and 'admission_pending' not in payload):
            raise OSError('publication cut')
        return result
    def interrupted_dependency(*args, **kwargs):
        result = dependency(*args, **kwargs)
        if cut == 'dependency':
            raise OSError('publication cut')
        return result
    monkeypatch.setattr(store, 'cache_source', interrupted_cache)
    monkeypatch.setattr(store, 'add_dependency', interrupted_dependency)
    new = [DiscoveredTask('github', '249', 'new first', body='new approved pin', dependencies=('250',)),
           DiscoveredTask('github', '250', 'new second', body='new sibling authority')]
    try:
        with pytest.raises(OSError, match='publication cut'):
            sync_source(store, new)
        assert all(item == before for item in seen)
        assert snapshot(observer.conn) == before
        observer.close()
        observer = Store(store.db_path)
        assert snapshot(observer.conn) == before
        monkeypatch.undo()
        sync_source(store, new)
        assert observer.get_task('249')['title'] == 'new first'
        assert observer.incomplete_dependencies('249') == ['250']
        assert observer.source_state('github', '250')['objective'] == 'new sibling authority'
    finally:
        observer.close()
        store.close()


@pytest.mark.parametrize('abort', ['exception', 'caught_nested_error', 'rollback', 'nested', 'script'])
def test_outer_publication_owns_helper_commits_and_rolls_back_all_failure_paths(tmp_path, abort):
    from stagemesh.persistence import StoreValidationError
    store = _store(tmp_path)
    observer = Store(store.db_path)
    try:
        with pytest.raises((OSError, StoreValidationError)):
            with store.conn.atomic():
                store.upsert_task('not visible yet', source='github', source_id='249')
                store.cache_source('github', '249', {'revision': 'new'}, 'OPEN')
                store.conn.commit()
                assert observer.get_task('249') is None and observer.source_state('github', '249') == {}
                if abort == 'exception':
                    raise OSError('cut')
                if abort == 'caught_nested_error':
                    try:
                        with store.conn:
                            raise OSError('nested cut')
                    except OSError:
                        pass
                elif abort == 'rollback':
                    store.conn.rollback()
                elif abort == 'nested':
                    with store.conn.atomic():
                        pass
                elif abort == 'script':
                    store.conn.executescript('SELECT 1;')
        assert observer.get_task('249') is None and observer.source_state('github', '249') == {}
        assert not store.conn.in_transaction
        store.upsert_task('normal commit restored', source='github', source_id='250')
        assert observer.get_task('250') is not None
    finally:
        observer.close()
        store.close()


def test_source_refresh_refuses_an_existing_uncommitted_transaction(tmp_path):
    from stagemesh.persistence import StoreValidationError
    store = _store(tmp_path)
    observer = Store(store.db_path)
    try:
        store.conn.execute('BEGIN')
        store.conn.execute("INSERT INTO audit_events VALUES ('pending','fixture','{}',0)")
        with pytest.raises(StoreValidationError, match='committed connection'):
            sync_source(store, [DiscoveredTask('github', '249', 'work')])
        assert store.conn.in_transaction
        assert observer.conn.execute("SELECT 1 FROM audit_events WHERE id='pending'").fetchone() is None
        store.conn.rollback()
        assert observer.get_task('249') is None
    finally:
        observer.close()
        store.close()


@pytest.mark.parametrize('interrupt', [False, True])
def test_approved_spec_pin_dependency_and_receipt_publish_together(tmp_path, monkeypatch, interrupt):
    from stagemesh import task_sources
    store = _store(tmp_path)
    observer = Store(store.db_path)
    store.upsert_task('specification', source='github', source_id='248')
    sync_source(store, [DiscoveredTask('github', '249', 'implementation', dependencies=('248',))])
    original = task_sources.record_audit
    observations = []
    def audit(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[1] == 'task.dependency_satisfied':
            observations.append(observer.incomplete_dependencies('249'))
            assert observer.source_state('github', '249').get('satisfied_dependencies') is None
            assert observer.conn.execute("SELECT 1 FROM audit_events WHERE event_type='task.dependency_satisfied'").fetchone() is None
            if interrupt:
                raise OSError('cut before approved pin publication')
        return result
    monkeypatch.setattr(task_sources, 'record_audit', audit)
    tasks = [DiscoveredTask('github', '249', 'implementation', satisfied_dependencies=(('248', 'a' * 40),))]
    try:
        if interrupt:
            with pytest.raises(OSError, match='approved pin'):
                sync_source(store, tasks)
            assert observer.incomplete_dependencies('249') == ['248']
            assert observer.source_state('github', '249').get('satisfied_dependencies') is None
        else:
            sync_source(store, tasks)
            assert observer.incomplete_dependencies('249') == []
            assert observer.source_state('github', '249')['satisfied_dependencies'][0]['commit'] == 'a' * 40
            assert observer.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='task.dependency_satisfied'").fetchone()[0] == 1
        assert observations == [['248']]
    finally:
        observer.close()
        store.close()


@pytest.mark.parametrize('rollback', [False, True])
def test_stale_claim_waits_for_atomic_source_publication_and_rechecks(tmp_path, rollback):
    from threading import Event, Thread
    store = _store(tmp_path)
    store.upsert_task('prerequisite', source='github', source_id='248')
    sync_source(store, [DiscoveredTask('github', '249', 'previously runnable')])
    publishing, release, claiming, finished = (Event() for _ in range(4))
    claims, errors = [], []
    def writer():
        worker = Store(store.db_path)
        cache = worker.cache_source
        def pause(*args, **kwargs):
            value = cache(*args, **kwargs)
            if not publishing.is_set():
                publishing.set()
                assert release.wait(5)
                if rollback:
                    raise OSError('cut')
            return value
        worker.cache_source = pause
        try:
            sync_source(worker, [DiscoveredTask('github', '249', 'now depends', dependencies=('248',))])
        except OSError:
            if not rollback:
                errors.append('unexpected publication failure')
        except BaseException as exc:
            errors.append(exc)
        finally:
            worker.close()
    def claimant():
        worker = Store(store.db_path)
        try:
            assert Scheduler(worker).decision('249').eligible
            claiming.set()
            claims.append(worker.acquire_claim('249', 'stale-observer'))
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()
            worker.close()
    first, second = Thread(target=writer), Thread(target=claimant)
    first.start()
    try:
        assert publishing.wait(5)
        assert Scheduler(store).decision('249').eligible  # Previous complete snapshot remains readable.
        second.start()
        assert claiming.wait(5)
        assert not finished.wait(0.1)
        release.set()
        first.join(5)
        second.join(5)
        assert not first.is_alive() and not second.is_alive() and not errors
        assert len(claims) == 1 and bool(claims[0]) is rollback
        assert store.has_active_claim('249') is rollback
    finally:
        release.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)
        store.close()


@pytest.mark.parametrize("source,retired", [("github", False), ("github", True), ("local-json", False)])
def test_observer_cannot_admit_a_source_task_before_dependencies_or_retirement(tmp_path, monkeypatch, source, retired):
    store = _store(tmp_path)
    observer = Store(store.db_path)
    store.upsert_task("unfinished prerequisite", source=source, source_id="248")
    upsert = store.upsert_task
    observed = []

    def paused_upsert(*args, **kwargs):
        task_id = upsert(*args, **kwargs)
        if task_id == "249":
            decision = Scheduler(observer).decision(task_id)
            observed.append(decision)
            assert not decision.eligible, "source sync published a runnable task before its prerequisite/retirement"
            assert observer.acquire_claim(task_id, "concurrent-observer") is None
        return task_id

    monkeypatch.setattr(store, "upsert_task", paused_upsert)
    try:
        sync_source(store, [DiscoveredTask(
            source, "249", "dependent work", dependencies=("248",),
            labels=("stagemesh:blocked",) if retired else ("stagemesh:ready",),
            eligible=not retired,
        )])
        assert observed
        assert not Scheduler(observer).decision("249").eligible
        assert not observer.has_active_claim("249")
    finally:
        observer.close()
        store.close()


@pytest.mark.parametrize("marker", [False, None, {}, "unknown"])
def test_unrecognized_pending_markers_refuse_stale_admission_without_releasing_claims(tmp_path, marker):
    store = _store(tmp_path)
    observer = Store(store.db_path)
    task_id = store.upsert_task("work", source="github", source_id="249")
    assert Scheduler(observer).decision(task_id).eligible  # a scheduler decision captured before sync starts
    claim = store.acquire_claim(task_id, "original-worker")
    store.conn.execute("UPDATE claims SET lease_expires_at=0 WHERE id=?", (claim,))
    store.conn.commit()
    store.cache_source("github", "249", {"state": "OPEN", "eligible": True, "admission_pending": marker}, "OPEN")
    try:
        assert Scheduler(observer).decision(task_id).reason == "source synchronization incomplete"
        assert observer.acquire_claim(task_id, "stale-observer") is None
        assert store.conn.execute("SELECT active FROM claims WHERE id=?", (claim,)).fetchone()[0] == 1
    finally:
        observer.close()
        store.close()


def test_failed_sync_and_unrelated_scan_cannot_publish_partial_dependencies(tmp_path, monkeypatch):
    from stagemesh.domain import Stage

    store = _store(tmp_path)
    observer = Store(store.db_path)
    store.upsert_task("prerequisite", source="github", source_id="248")
    tasks = [DiscoveredTask("github", "249", "dependent", dependencies=("248",))]
    add_dependency = store.add_dependency

    def fail(*args):
        raise OSError("fixture interrupted during dependency publication")

    monkeypatch.setattr(store, "add_dependency", fail)
    try:
        with pytest.raises(OSError, match="fixture interrupted"):
            sync_source(store, tasks)
        assert Scheduler(observer).decision("249").reason == "missing"
        assert observer.acquire_claim("249", "observer") is None
        sync_source(store, [])
        sync_source(store, [DiscoveredTask("other-source", "unrelated", "unrelated")])
        assert store.source_state("github", "249") == {}
        assert observer.acquire_claim("249", "observer") is None
        monkeypatch.setattr(store, "add_dependency", add_dependency)
        sync_source(store, tasks)
        assert "admission_pending" not in store.source_state("github", "249")
        assert Scheduler(observer).decision("249").reason == "waiting for 248"
        store.advance_task("248", Stage.DONE)
        assert Scheduler(observer).decision("249").eligible
        assert observer.acquire_claim("249", "observer")
    finally:
        observer.close()
        store.close()


@pytest.mark.parametrize('existing', [False, True])
def test_real_parent_exit_rolls_back_snapshot_and_releases_sync_lock(tmp_path, existing):
    import os
    import subprocess
    import sys
    from pathlib import Path

    import stagemesh

    store = _store(tmp_path)
    store.upsert_task("prerequisite", source="github", source_id="248")
    claim = None
    if existing:
        store.upsert_task('previous complete task', source='github', source_id='249')
        store.cache_source('github', '249', {'eligible': True, 'state': 'OPEN', 'revision': 'old'}, 'OPEN')
        claim = store.acquire_claim('249', 'original-worker')
    script = """
import os, sys
from pathlib import Path
from stagemesh.persistence import Store
from stagemesh.task_sources import DiscoveredTask, sync_source
store = Store(Path(sys.argv[1]))
original = store.upsert_task
def interrupted(*args, **kwargs):
    result = original(*args, **kwargs)
    if result == '249':
        os._exit(73)
    return result
store.upsert_task = interrupted
sync_source(store, [DiscoveredTask('github', '249', 'dependent', dependencies=('248',))])
"""
    env = {**os.environ, "PYTHONPATH": str(Path(stagemesh.__file__).parent.parent)}
    try:
        child = subprocess.run([sys.executable, "-c", script, str(store.db_path)], env=env, capture_output=True, text=True, timeout=15, check=False)
        assert child.returncode == 73, child.stderr
        if existing:
            assert store.get_task('249')['title'] == 'previous complete task'
            assert store.source_state('github', '249')['revision'] == 'old'
            assert store.conn.execute('SELECT active FROM claims WHERE id=?', (claim,)).fetchone()[0] == 1
        else:
            assert Scheduler(store).decision("249").reason == "missing"
            assert store.source_state("github", "249") == {}
        assert store.acquire_claim("249", "observer") is None
        sync_source(store, [DiscoveredTask("github", "249", "dependent", dependencies=("248",))])
        assert "admission_pending" not in store.source_state("github", "249")
        assert Scheduler(store).decision("249").reason == "waiting for 248"
    finally:
        store.close()


def test_concurrent_source_writers_cannot_publish_another_writers_partial_state(tmp_path):
    from threading import Event, Thread

    store = _store(tmp_path)
    for source_id in ("248", "250"):
        store.upsert_task("prerequisite", source="github", source_id=source_id)
    first_pending, release_first, second_started, second_mutation = (Event() for _ in range(4))
    errors = []

    def writer(dependency):
        worker = Store(store.db_path)
        original = worker.upsert_task

        def upsert(*args, **kwargs):
            result = original(*args, **kwargs)
            if result == "249":
                if dependency == "248":
                    first_pending.set()
                    assert release_first.wait(5)
                else:
                    second_mutation.set()
            return result

        worker.upsert_task = upsert
        try:
            if dependency == "250":
                second_started.set()
            sync_source(worker, [DiscoveredTask("github", "249", "dependent", dependencies=(dependency,))])
        except BaseException as exc:  # noqa: BLE001 -- marshal writer failures to the test thread
            errors.append(exc)
        finally:
            worker.close()

    first, second = Thread(target=writer, args=("248",)), Thread(target=writer, args=("250",))
    first.start()
    try:
        assert first_pending.wait(5)
        second.start()
        assert second_started.wait(5)
        assert not second_mutation.wait(0.2), "source writer bypassed database-scoped publication lock"
        assert Scheduler(store).decision("249").reason == "missing"
        assert store.acquire_claim("249", "observer") is None
        release_first.set()
        first.join(5)
        second.join(5)
        assert not first.is_alive() and not second.is_alive() and not errors
        assert second_mutation.is_set()
        assert "admission_pending" not in store.source_state("github", "249")
        assert store.incomplete_dependencies("249") == ["250"]
    finally:
        release_first.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)
        store.close()


def test_memory_source_sync_does_not_create_an_invalid_lock_filename():
    from pathlib import Path

    store = Store(Path(":memory:"))
    store.migrate()
    try:
        assert sync_source(store, [DiscoveredTask("github", "249", "work")]) == ["249"]
        assert Scheduler(store).decision("249").eligible
        assert "admission_pending" not in store.source_state("github", "249")
    finally:
        store.close()


@pytest.mark.parametrize("change", ["dependency", "retirement", "objective"])
def test_stale_decision_cannot_claim_after_changed_source_state_is_fully_published(tmp_path, change):
    store = _store(tmp_path)
    observer = Store(store.db_path)
    store.upsert_task("prerequisite", source="github", source_id="248")
    store.upsert_task("previously runnable", source="github", source_id="249")
    assert Scheduler(observer).decision("249").eligible
    task = DiscoveredTask(
        "github", "249", "updated work", dependencies=("248",) if change == "dependency" else (),
        eligible=change != "retirement",
        labels=("stagemesh:objective",) if change == "objective" else (),
    )
    try:
        sync_source(store, [task])
        assert "admission_pending" not in store.source_state("github", "249")  # publication finished, so pending alone is insufficient
        assert not Scheduler(observer).decision("249").eligible
        assert observer.acquire_claim("249", "stale-worker") is None
        assert not observer.has_active_claim("249")
    finally:
        observer.close()
        store.close()


def test_restoring_a_source_retired_task_keeps_admission_fenced_until_dependencies_finish(tmp_path, monkeypatch):
    store = _store(tmp_path)
    observer = Store(store.db_path)
    store.upsert_task("prerequisite", source="github", source_id="248")
    store.upsert_task("previously retired", source="github", source_id="249")
    sync_source(store, [DiscoveredTask("github", "249", "closed", eligible=False, state="CLOSED")])
    restore = store.restore_source_task
    observed = []

    def paused_restore(*args, **kwargs):
        result = restore(*args, **kwargs)
        observed.append(Scheduler(observer).decision("249"))
        assert store.get_task("249")["status"] == "OPEN"
        assert not observed[-1].eligible
        assert observer.acquire_claim("249", "stale-worker") is None
        return result

    monkeypatch.setattr(store, "restore_source_task", paused_restore)
    try:
        sync_source(store, [DiscoveredTask("github", "249", "restored", dependencies=("248",))])
        assert observed and "admission_pending" not in store.source_state("github", "249")
        assert Scheduler(observer).decision("249").reason == "waiting for 248"
    finally:
        observer.close()
        store.close()
