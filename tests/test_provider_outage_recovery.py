from __future__ import annotations

import sys
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest
from test_parallel import Rig, ScriptedExecutor

import stagemesh.coordinator as coordinator_module
import stagemesh.provider_pool as provider_pool_module
from stagemesh.domain import ExecutionKind, ExecutionStatus
from stagemesh.execution import ExecutionResult
from stagemesh.persistence import Store
from stagemesh.provider_cooldown import active_cooldowns, clear_cooldown
from stagemesh.provider_pool import IMPLEMENT, REVIEW, PooledExecutor, ProviderLog, ProviderPool
from stagemesh.providers import RuntimeCommandAdapter
from stagemesh.queue_run import QueueRunner
from stagemesh.workspace_guard import owned_workspace


def pool_for(cooldown=0.2):
    adapter = RuntimeCommandAdapter(name="scripted", command=(sys.executable,), capabilities=("code", "review"))
    return ProviderPool([adapter], {IMPLEMENT: ("scripted",), REVIEW: ("scripted",)},
                        cooldown_seconds=cooldown, log=ProviderLog(echo=False))


@pytest.mark.parametrize("stage", [IMPLEMENT, REVIEW])
@pytest.mark.parametrize("later_short_wait", [False, True])
@pytest.mark.parametrize("clear_provider", ["scripted", "*"])
def test_recorded_weekly_deadline_survives_restart_and_fixed_lookback(tmp_path, monkeypatch, stage, later_short_wait, clear_provider):
    from stagemesh.persistence import Store
    from stagemesh.provider_cooldown import active_cooldowns

    rig = Rig(tmp_path, ["A"])
    pool = pool_for()
    observed = time.time() - 86400
    deadline = observed + 7 * 86400
    rig.store.add_audit_event("provider.failure", {
        "task_id": "A", "stage": stage, "provider": "scripted",
        "reason": "quota_rate_limit", "retry_at": deadline,
    })
    rig.store.conn.execute("UPDATE audit_events SET created_at=? WHERE event_type='provider.failure'", (observed,))
    rig.store.conn.commit()
    if later_short_wait:
        rig.store.add_audit_event("provider.failure", {
            "task_id": "A", "stage": stage, "provider": "scripted",
            "reason": "transient_provider_failure", "retry_at": observed + 3600,
        })
    path = rig.store.db_path
    rig.store.close()
    store = Store(path)
    try:
        before = list(store.conn.iterdump())
        assert not pool.evaluate(store, stage, "A")[0].eligible
        assert pool.next_retry_at(store, stage, "A") == deadline
        if stage == REVIEW:
            assert pool.next_retry_at(store, stage, "A", "scripted") is None
        assert active_cooldowns(store, pool.cooldown_seconds)[0]["retry_at"] == deadline
        assert list(store.conn.iterdump()) == before
        monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: deadline))
        assert pool.evaluate(store, stage, "A")[0].eligible
        assert active_cooldowns(store, pool.cooldown_seconds, now=deadline) == []
        monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: time.time()))
        store.add_audit_event("provider.cooldown_cleared", {"provider": clear_provider})
        for _ in range(201):
            store.add_audit_event("provider.cooldown_cleared", {"provider": "unrelated"})
        store.close()
        store = Store(path)
        assert pool.evaluate(store, stage, "A")[0].eligible
        assert pool.next_retry_at(store, stage, "A") is None
        assert active_cooldowns(store, pool.cooldown_seconds) == []
    finally:
        store.close()


@pytest.mark.parametrize("reason,temporary", [
    ("transient_provider_failure", True), ("quota_rate_limit", True),
    ("authentication_failure", False), ("provider_unavailable", False),
    ("no_implementation_change", False),
])
def test_only_temporary_capacity_has_retry_deadline(tmp_path, reason, temporary):
    rig = Rig(tmp_path, ["A"])
    pool = pool_for()
    pool.record_failure(rig.store, IMPLEMENT, "A", "scripted", reason)
    deadline = pool.next_retry_at(rig.store, IMPLEMENT, "A")
    assert (deadline is not None) == temporary
    assert pool.next_retry_at(rig.store, REVIEW, "A", "scripted") is None


def test_cooldown_ends_at_exact_deadline(tmp_path, monkeypatch):
    rig = Rig(tmp_path, ["A"])
    pool = pool_for()
    monkeypatch.setattr(
        provider_pool_module,
        "time",
        SimpleNamespace(time=lambda: 1000.0, monotonic=time.monotonic),
    )
    pool.record_failure(rig.store, IMPLEMENT, "A", "scripted", "transient_provider_failure")
    assert not pool.evaluate(rig.store, IMPLEMENT, "A")[0].eligible
    monkeypatch.setattr(
        provider_pool_module,
        "time",
        SimpleNamespace(time=lambda: 1000.2, monotonic=time.monotonic),
    )
    assert pool.evaluate(rig.store, IMPLEMENT, "A")[0].eligible


def test_shared_capacity_wait_crosses_stages_without_breaking_independence(tmp_path):
    from stagemesh.concurrency import ProviderLimiter
    rig = Rig(tmp_path, ["A"])
    pool = pool_for()
    pool.limiter = ProviderLimiter()
    pool.limiter.cool_down("scripted", 60, "transient_provider_failure")
    assert pool.next_retry_at(rig.store, REVIEW, "A", "other") > time.time()
    pool.record_failure(rig.store, REVIEW, "A", "scripted", "transient_provider_failure")
    assert pool.next_retry_at(rig.store, REVIEW, "A", "other") == pool.limiter.temporary_retry_at("scripted")
    assert pool.next_retry_at(rig.store, REVIEW, "A", "scripted") is None
    pool.limiter.cool_down("scripted", 60, "authentication_failure")
    pool.record_failure(rig.store, REVIEW, "A", "scripted", "authentication_failure")
    assert pool.next_retry_at(rig.store, REVIEW, "A", "other") is None


@pytest.mark.parametrize(("recorded_stage", "restart_stage"), [(IMPLEMENT, REVIEW), (REVIEW, IMPLEMENT)])
def test_provider_quota_remains_shared_across_stages_after_reopen(tmp_path, monkeypatch, recorded_stage, restart_stage):
    rig = Rig(tmp_path, ["A", "B"])
    deadline = time.time() + 7 * 86400
    rig.store.add_audit_event("provider.failure", {
        "task_id": "A", "stage": recorded_stage, "provider": "scripted",
        "reason": "quota_rate_limit", "retry_at": deadline,
    })
    path = rig.store.db_path
    rig.store.close()
    store = Store(path)
    try:
        pool = pool_for()
        assert not pool.evaluate(store, restart_stage, "B", "other")[0].eligible
        assert pool.next_retry_at(store, restart_stage, "B", "other") == deadline
        assert active_cooldowns(store, pool.cooldown_seconds)[0]["retry_at"] == deadline
        if restart_stage == REVIEW:
            assert pool.next_retry_at(store, restart_stage, "B", "scripted") is None
        monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: deadline))
        assert pool.evaluate(store, restart_stage, "B", "other")[0].eligible
        assert pool.next_retry_at(store, restart_stage, "B", "other") is None
    finally:
        store.close()


def test_task_local_failure_does_not_cross_stages_after_reopen(tmp_path):
    rig = Rig(tmp_path, ["A"])
    pool_for(cooldown=60).record_failure(rig.store, IMPLEMENT, "A", "scripted", "no_implementation_change")
    path = rig.store.db_path
    rig.store.close()
    store = Store(path)
    try:
        pool = pool_for(cooldown=60)
        assert pool.evaluate(store, REVIEW, "A", "other")[0].eligible
        assert pool.next_retry_at(store, REVIEW, "A", "other") is None
    finally:
        store.close()


def test_available_cli_does_not_clear_the_same_providers_active_quota(tmp_path):
    path = tmp_path / "cooldowns.db"
    now = time.time()
    with closing(Store(path)) as store:
        store.migrate()
        store.add_audit_event("provider.failure", {
            "task_id": "A", "stage": IMPLEMENT, "provider": "scripted",
            "reason": "quota_rate_limit", "retry_at": now + 86400,
        })
        store.add_audit_event("provider.failure", {
            "task_id": "B", "stage": REVIEW, "provider": "scripted",
            "reason": "provider_unavailable", "retry_at": now + 60,
        })
    with closing(Store(path)) as store:
        pool = pool_for(cooldown=60)
        verdict = pool.evaluate(store, REVIEW, "B", "other")[0]
        assert not verdict.eligible and verdict.reason.startswith("provider_cooldown: quota_rate_limit")
        assert pool.next_retry_at(store, REVIEW, "B", "other") == now + 86400
        cooldown, = active_cooldowns(store, 60)
        assert cooldown["failure_class"] == "quota_rate_limit"
        assert cooldown["stages"] == [IMPLEMENT]
        assert clear_cooldown(store, "scripted", 60) == ["scripted"]
        assert pool.evaluate(store, REVIEW, "B", "other")[0].eligible
        assert not pool.evaluate(store, REVIEW, "B", "scripted")[0].eligible


@pytest.mark.parametrize(("reason", "active"), [
    ("authentication_failure", False), ("authentication_failure", True),
    ("no_implementation_change", False),
])
def test_only_active_non_temporary_failure_can_mask_cross_stage_quota(tmp_path, reason, active):
    with closing(Store(tmp_path / "cooldowns.db")) as store:
        store.migrate()
        now = time.time()
        store.add_audit_event("provider.failure", {
            "task_id": "A", "stage": IMPLEMENT, "provider": "scripted",
            "reason": "quota_rate_limit", "retry_at": now + 86400,
        })
        store.add_audit_event("provider.failure", {
            "task_id": "B", "stage": REVIEW, "provider": "scripted",
            "reason": reason, "retry_at": now + 60 if active else now - 60,
        })
        pool = pool_for(cooldown=60)
        verdict = pool.evaluate(store, REVIEW, "B", "other")[0]
        assert not verdict.eligible
        assert verdict.reason.startswith(
            "provider_cooldown: authentication_failure" if active else "provider_cooldown: quota_rate_limit",
        )
        assert pool.next_retry_at(store, REVIEW, "B", "other") == (None if active else now + 86400)


@pytest.mark.parametrize("auth_first", [False, True])
def test_active_auth_block_never_projects_a_quota_wake_for_that_provider(tmp_path, monkeypatch, auth_first):
    from stagemesh.concurrency import ProviderLimiter

    now = time.time()
    with closing(Store(tmp_path / "cooldowns.db")) as store:
        store.migrate()
        auth = {
            "task_id": "A", "stage": REVIEW, "provider": "scripted",
            "reason": "authentication_failure", "retry_at": now + 600,
        }
        quota = {
            "task_id": "B", "stage": IMPLEMENT, "provider": "scripted",
            "reason": "quota_rate_limit", "retry_at": now + 15,
        }
        for failure in ((auth, quota) if auth_first else (quota, auth)):
            store.add_audit_event("provider.failure", failure)
        scripted = pool_for(cooldown=60).adapters["scripted"]
        fallback = RuntimeCommandAdapter("fallback", (sys.executable, "-V"), capabilities=("review",))
        pool = ProviderPool([scripted, fallback], {REVIEW: ("scripted", "fallback")}, cooldown_seconds=60)
        assert pool.evaluate(store, REVIEW, "B", "builder")[0].reason.startswith("provider_cooldown: authentication_failure")
        assert pool.next_retry_at(store, REVIEW, "B", "builder") is None

        pool.limiter = ProviderLimiter()
        pool.limiter.cool_down("scripted", 15, "quota_rate_limit")
        assert pool.evaluate(store, REVIEW, "B", "builder")[0].reason.startswith("provider_cooldown: authentication_failure")
        assert pool.next_retry_at(store, REVIEW, "B", "builder") is None
        store.add_audit_event("provider.failure", {
            "task_id": "B", "stage": REVIEW, "provider": "fallback",
            "reason": "transient_provider_failure", "retry_at": now + 30,
        })
        assert pool.next_retry_at(store, REVIEW, "B", "builder") == now + 30
        assert pool.next_retry_at(store, REVIEW, "B", "fallback") is None

        pool.limiter = None
        monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: now + 15))
        verdicts = {item.provider: item for item in pool.evaluate(store, REVIEW, "B", "builder")}
        assert not verdicts["scripted"].eligible and verdicts["scripted"].reason.startswith("provider_cooldown: authentication_failure")
        assert pool.next_retry_at(store, REVIEW, "B", "builder") == now + 30


def test_successful_review_does_not_leave_a_task_local_wake_blocker(tmp_path):
    now = time.time()
    with closing(Store(tmp_path / "cooldowns.db")) as store:
        store.migrate()
        store.add_audit_event("provider.failure", {
            "task_id": "A", "stage": REVIEW, "provider": "scripted",
            "reason": "review_failure", "retry_at": now + 600,
        })
        store.add_audit_event("provider.used", {
            "task_id": "A", "stage": REVIEW, "provider": "scripted", "outcome": "ANSWERED",
        })
        store.add_audit_event("provider.failure", {
            "task_id": "B", "stage": IMPLEMENT, "provider": "scripted",
            "reason": "quota_rate_limit", "retry_at": now + 15,
        })
        assert pool_for(cooldown=60).next_retry_at(store, REVIEW, "A", "builder") == now + 15


def test_live_shared_auth_block_masks_only_its_own_cross_stage_quota(tmp_path, monkeypatch):
    import stagemesh.concurrency as concurrency_module
    from stagemesh.concurrency import ProviderLimiter

    now = time.time()
    clock = [now]
    fake_time = SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic)
    monkeypatch.setattr(concurrency_module, "time", fake_time)
    monkeypatch.setattr(provider_pool_module, "time", fake_time)
    with closing(Store(tmp_path / "cooldowns.db")) as store:
        store.migrate()
        store.add_audit_event("provider.failure", {
            "task_id": "A", "stage": IMPLEMENT, "provider": "scripted",
            "reason": "authentication_failure", "retry_at": now + 10,
        })
        store.add_audit_event("provider.failure", {
            "task_id": "B", "stage": IMPLEMENT, "provider": "scripted",
            "reason": "quota_rate_limit", "retry_at": now + 15,
        })
        scripted = pool_for(cooldown=60).adapters["scripted"]
        fallback = RuntimeCommandAdapter("fallback", (sys.executable, "-V"), capabilities=("review",))
        limiter = ProviderLimiter()
        limiter.cool_down("scripted", 10, "authentication_failure")
        pool = ProviderPool([scripted, fallback], {REVIEW: ("scripted", "fallback")}, cooldown_seconds=60, limiter=limiter)
        verdict = pool.evaluate(store, REVIEW, "B", "builder")[0]
        assert not verdict.eligible and verdict.reason.startswith("provider_cooldown: authentication_failure")
        assert pool.next_retry_at(store, REVIEW, "B", "builder") is None
        limiter.cool_down("fallback", 30, "transient_provider_failure")
        assert pool.next_retry_at(store, REVIEW, "B", "builder") == now + 30
        assert pool.next_retry_at(store, REVIEW, "B", "fallback") is None
        clock[0] = now + 10
        assert pool.next_retry_at(store, REVIEW, "B", "builder") == now + 15


def test_automatic_cli_recovery_keeps_newer_and_other_stage_failures(tmp_path, monkeypatch):
    with closing(Store(tmp_path / "cooldowns.db")) as store:
        store.migrate()
        pool = pool_for(cooldown=60)
        for stage in (IMPLEMENT, REVIEW):
            pool.record_failure(store, stage, "A", "scripted", "provider_unavailable")
        real_capacity = provider_pool_module._stage_capacity
        checks = 0

        def capacity(adapter, capability):
            nonlocal checks
            checks += 1
            if checks == 2:
                pool.record_failure(store, REVIEW, "B", "scripted", "provider_unavailable")
            return real_capacity(adapter, capability)

        monkeypatch.setattr(provider_pool_module, "_stage_capacity", capacity)
        assert not pool.evaluate(store, REVIEW, "B", "other")[0].eligible
        assert active_cooldowns(store, 60)[0]["stages"] == [IMPLEMENT, REVIEW]
        assert pool.evaluate(store, REVIEW, "B", "other")[0].eligible
        assert active_cooldowns(store, 60)[0]["stages"] == [IMPLEMENT]
        assert pool.evaluate(store, IMPLEMENT, "A")[0].eligible
        assert active_cooldowns(store, 60) == []


@pytest.mark.parametrize("control", ["recover", "existing", "pause", "stop", "finite"])
def test_queue_recovers_or_honors_control_during_outage(tmp_path, monkeypatch, control):
    rig = Rig(tmp_path, ["A"])
    scripted = ScriptedExecutor(rig.files)
    pool = pool_for(2 if control == "existing" else 0.2 if control == "recover" else 60)
    calls = []

    def execute(adapter, store, task_id, claim_id, project):
        calls.append(task_id)
        if len(calls) == 1 and control != "existing":
            return ExecutionResult(ExecutionStatus.FAILED, capacity_failure=True,
                                   failure_reason="transient_provider_failure")
        with owned_workspace(store, project, task_id, ExecutionKind.IMPLEMENTATION, claim_id=claim_id) as lease:
            result = scripted.run(store, task_id, claim_id, project)
            lease.seal(result.candidate_sha)
            return result

    monkeypatch.setattr(RuntimeCommandAdapter, "execute", execute)
    now = [time.time()]
    monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic))
    provider_waits = []

    def provider_waiter(seconds):
        provider_waits.append(seconds)
        now[0] += seconds
        return False

    runner = rig.runner(PooledExecutor(pool), runner_class=QueueRunner,
                        wait_for_providers=control != "finite", clock=lambda: now[0],
                        provider_waiter=provider_waiter)
    if control == "existing":
        pool.record_failure(rig.store, IMPLEMENT, "A", "scripted", "transient_provider_failure")
    original_note = runner.note

    def note(task_id, event, **detail):
        original_note(task_id, event, **detail)
        if event == "waiting_for_provider":
            if control == "pause":
                runner.pause_admission()
            if control == "stop":
                runner.stop_admission()

    runner.note = note
    summary = runner.run()
    assert len(summary.tasks) == 1
    assert not rig.store.conn.execute("SELECT 1 FROM claims WHERE active=1").fetchall()
    if control in {"recover", "existing"}:
        assert 0 < sum(provider_waits) <= 2.5
        assert calls == (["A"] if control == "existing" else ["A", "A"])
        assert summary.succeeded, summary.to_dict()
        assert rig.store.get_task("A")["status"] == "DONE"
        assert summary.tasks[0].summary.detail["provider_wait_history"]
    else:
        assert not provider_waits
        assert calls == ["A"]
        assert rig.store.get_task("A")["status"] == "OPEN"


def test_queue_recovers_independent_review_without_reimplementing(tmp_path, monkeypatch):
    from stagemesh.review import Reviewer
    rig = Rig(tmp_path, ["A"])
    executor = ScriptedExecutor(rig.files)
    adapter = RuntimeCommandAdapter(name="independent", command=(sys.executable,), capabilities=("review",))
    pool = ProviderPool([adapter], {REVIEW: ("independent",)}, cooldown_seconds=0.2,
                        log=ProviderLog(echo=False))
    now = [time.time()]
    monkeypatch.setattr(
        provider_pool_module,
        "time",
        SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic),
    )
    reviews = []

    def review(adapter, prompt, project, candidate_sha):
        reviews.append(candidate_sha)
        if len(reviews) == 1:
            return '{"decision":"INFRASTRUCTURE_FAILURE","reason":"transient_provider_failure"}'
        return '{"decision":"PASS","findings":[]}'

    monkeypatch.setattr(RuntimeCommandAdapter, "review_candidate", review)

    class AvailableDispatch:
        @contextmanager
        def hold(self, _owner):
            yield

    # Dispatch-lock behavior has dedicated native acceptance tests. Isolate this test from
    # host file-lock semantics so it measures only provider cooldown and review recovery.
    monkeypatch.setattr(coordinator_module, "stage_dispatch_lock", lambda *_args: AvailableDispatch())

    def provider_waiter(seconds):
        now[0] += seconds
        return False

    runner = rig.runner(
        executor,
        runner_class=QueueRunner,
        clock=lambda: now[0],
        provider_waiter=provider_waiter,
    )
    make = runner.make_coordinator

    def coordinator(target, store, task_id):
        result = make(target, store, task_id)
        result.reviewer = Reviewer(require_independent=True, review_pool=pool)
        return result

    runner.make_coordinator = coordinator
    summary = runner.run()
    assert summary.succeeded, summary.to_dict()
    assert len(reviews) == 2 and reviews[0] == reviews[1]
    assert len([entry for entry in executor.log if entry[0] == "start"]) == 1
