from __future__ import annotations

import json
import sqlite3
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
from stagemesh.provider_pause import set_provider_paused
from stagemesh.provider_pool import IMPLEMENT, REVIEW, PooledExecutor, ProviderLog, ProviderPool
from stagemesh.providers import RuntimeCommandAdapter
from stagemesh.queue_run import QueueRunner
from stagemesh.workspace_guard import owned_workspace


def pool_for(cooldown=0.2):
    adapter = RuntimeCommandAdapter(name="scripted", command=(sys.executable,), capabilities=("code", "review"))
    return ProviderPool([adapter], {IMPLEMENT: ("scripted",), REVIEW: ("scripted",)},
                        cooldown_seconds=cooldown, log=ProviderLog(echo=False))


def _record_protected_delivery_scope(store, task_id):
    from stagemesh.exact_delivery import POLICY_EVENT

    store.add_audit_event(POLICY_EVENT, {"task_id": task_id})


@pytest.fixture
def governed_review_outage(tmp_path):
    from test_provider_acceptance import _dispatch_receipt
    from test_provider_operations import inputs
    from test_provider_pool import _provider_executables

    from stagemesh import provider_operations as operations
    from stagemesh.contracts import bind_contract
    from stagemesh.provider_acceptance import record_dispatch_qualification
    from stagemesh.review_identity import command_snapshot, record_implementation_identity

    runtime = tmp_path / ".stagemesh"
    runtime.mkdir()
    (runtime / "config.json").write_text('{"github":{"owner":"org","repo":"repo"}}', encoding="utf-8")
    store = Store(runtime / "stagemesh.sqlite3")
    try:
        store.migrate()
        store.upsert_task("fixture delivery", source="github", source_id="1")
        baseline = store.set_task_baseline("1", "a" * 40)
        bound = bind_contract(tmp_path, "1", baseline_sha=baseline)
        store.bind_task_contract("1", baseline, bound.version, bound.digest, bound.canonical_json)
        builder = RuntimeCommandAdapter("builder", (sys.executable, "-c", "print('build fixture')"))
        alias = RuntimeCommandAdapter("reviewer", (sys.executable, "-c", "print('review fixture')"))
        fallback_path = _provider_executables(tmp_path / "cli", ["fallback"])["fallback"]
        fallback = RuntimeCommandAdapter("fallback", (fallback_path, "-c", "print('fallback fixture')"))
        for adapter in (builder, alias, fallback):
            _dispatch_receipt(store, adapter)
        command = command_snapshot(builder.name, builder.command_for("code"), builder.all_commands())
        intent = operations.reserve_attempt(
            store, inputs(contract_digest=bound.digest, workload_digest=None), claim_id=None, command=command,
        )
        record_dispatch_qualification(store, intent, adapter=builder, capability="code", launch_cwd=tmp_path)
        candidate = "d" * 40
        store.add_candidate("1", candidate, builder.name, True)
        operations.finish_attempt(store, intent, ExecutionStatus.SUCCEEDED, candidate_sha=candidate)
        record_implementation_identity(store, "1", candidate, intent.execution_id, command)
        yield tmp_path, store, candidate, builder, alias, fallback
    finally:
        store.close()


@pytest.mark.parametrize("require_independent", [False, True])
def test_governed_review_pool_never_waits_for_an_executable_alias(
    governed_review_outage, monkeypatch, require_independent,
):
    from stagemesh import provider_operations as operations
    from stagemesh import provider_review_operations as review_operations
    from stagemesh.review_identity import command_snapshot

    project, store, candidate, builder, alias, _fallback = governed_review_outage
    deadline = time.time() + 6 * 86400
    store.add_audit_event("provider.failure", {
        "task_id": "2", "stage": IMPLEMENT, "provider": alias.name,
        "reason": "quota_rate_limit", "retry_at": deadline,
    })
    pool = ProviderPool(
        [builder, alias], {REVIEW: (alias.name,)}, project=project, require_independent=require_independent,
    )
    before = list(store.conn.iterdump())
    token = review_operations.enter_review(store, project, "1", candidate, "normal")
    try:
        command = command_snapshot(alias.name, alias.command_for("review"), alias.all_commands())
        with pytest.raises(operations.OperationRefusal, match="operation_review_not_independent"):
            review_operations.reserve_review(store, project, "1", candidate, command, adapter=alias, launch_cwd=project)
    finally:
        review_operations.leave_review(token)
    assert pool.next_retry_at(store, REVIEW, "1", builder.name) is None
    monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: deadline))
    verdict, = pool.evaluate(store, REVIEW, "1", builder.name)
    assert not verdict.eligible and verdict.reason.startswith("operation_review_not_independent")
    assert list(store.conn.iterdump()) == before


def test_governed_review_pool_preserves_only_a_qualified_fallback_deadline(governed_review_outage, monkeypatch):
    from test_provider_acceptance import _dispatch_receipt

    project, store, candidate, builder, alias, fallback = governed_review_outage
    now = time.time()
    for adapter, deadline in ((alias, now + 20), (fallback, now + 40)):
        store.add_audit_event("provider.failure", {
            "task_id": "2", "stage": IMPLEMENT, "provider": adapter.name,
            "reason": "quota_rate_limit", "retry_at": deadline,
        })
    pool = ProviderPool([builder, alias, fallback], {REVIEW: (alias.name, fallback.name)}, project=project)
    before = list(store.conn.iterdump())
    assert pool.next_retry_at(store, REVIEW, "1", builder.name) == now + 40
    assert list(store.conn.iterdump()) == before
    _dispatch_receipt(store, fallback, checked_at=0)
    assert pool.next_retry_at(store, REVIEW, "1", builder.name) is None
    _dispatch_receipt(store, fallback)
    monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: now + 40, monotonic=time.monotonic))
    adapter, verdicts = pool.review_adapter(store, "1", candidate, builder.name)
    assert adapter is not None and [item.name for item in adapter.adapters] == [fallback.name]
    assert {item.provider: item.eligible for item in verdicts} == {alias.name: False, fallback.name: True}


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


@pytest.mark.parametrize("stage", [IMPLEMENT, REVIEW])
@pytest.mark.parametrize("older_reason,older_wait,newer_wait,expected_reason", [
    ("quota_rate_limit", 86400, 300, "quota_rate_limit"),
    ("quota_rate_limit", 300, 86400, "transient_provider_failure"),
    ("quota_rate_limit", 86400, 86400, "transient_provider_failure"),
    ("authentication_failure", 300, 86400, "authentication_failure"),
])
def test_pool_display_uses_governing_cooldown_after_restart(
    tmp_path, monkeypatch, stage, older_reason, older_wait, newer_wait, expected_reason,
):
    now = 100000.0
    monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: now))

    def unexpected_launch(*_args, **_kwargs):
        pytest.fail("cooldown reporting launched a provider")

    monkeypatch.setattr(RuntimeCommandAdapter, "execute", unexpected_launch)
    monkeypatch.setattr(RuntimeCommandAdapter, "review_candidate", unexpected_launch)
    path = tmp_path / "cooldown.db"
    with closing(Store(path)) as store:
        store.migrate()
        for index, (reason, wait) in enumerate(((older_reason, older_wait), ("transient_provider_failure", newer_wait))):
            store.add_audit_event("provider.failure", {
                "task_id": "A", "stage": stage, "provider": "scripted", "reason": reason, "retry_at": now + wait,
            })
            store.conn.execute("UPDATE audit_events SET created_at=? WHERE rowid=last_insert_rowid()", (now - 2 + index,))
        store.conn.commit()

    pool = pool_for()
    with closing(Store(path)) as store:
        before = list(store.conn.iterdump())
        verdict, = pool.evaluate(store, stage, "A")
        cooldown, = active_cooldowns(store, pool.cooldown_seconds, now=now)
        assert not verdict.eligible
        assert verdict.reason.startswith(f"provider_cooldown: {expected_reason}")
        assert cooldown["failure_class"] == expected_reason
        if expected_reason == "authentication_failure":
            assert pool.next_retry_at(store, stage, "A") is None
        else:
            governing_wait = max(older_wait, newer_wait)
            assert f"{governing_wait}s left" in verdict.reason
            assert pool.next_retry_at(store, stage, "A") == cooldown["retry_at"] == now + governing_wait
        assert list(store.conn.iterdump()) == before


@pytest.mark.parametrize("durable_reason,durable_wait,limiter_reason,limiter_wait,display", [
    ("quota_rate_limit", 86400, "transient_provider_failure", 300, "durable"),
    ("quota_rate_limit", 300, "transient_provider_failure", 86400, "limiter"),
    ("quota_rate_limit", 86400, "transient_provider_failure", 86400, "limiter"),
    ("authentication_failure", 300, "transient_provider_failure", 86400, "durable"),
    ("quota_rate_limit", 86400, "authentication_failure", 300, "limiter"),
])
def test_pool_display_compares_durable_and_in_memory_deadlines(
    tmp_path, monkeypatch, durable_reason, durable_wait, limiter_reason, limiter_wait, display,
):
    from stagemesh import concurrency

    now = time.time()
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(provider_pool_module, "time", clock)
    monkeypatch.setattr(concurrency, "time", clock)
    pool = pool_for()
    pool.limiter = concurrency.ProviderLimiter()
    pool.limiter.cool_down("scripted", limiter_wait, limiter_reason)
    with closing(Store(tmp_path / "cooldown.db")) as store:
        store.migrate()
        store.add_audit_event("provider.failure", {
            "task_id": "A", "stage": IMPLEMENT, "provider": "scripted",
            "reason": durable_reason, "retry_at": now + durable_wait,
        })
        verdict, = pool.evaluate(store, IMPLEMENT, "A")
        assert not verdict.eligible
        if display == "limiter":
            assert verdict.reason == pool.limiter.cooling("scripted")
        else:
            assert verdict.reason.startswith(f"provider_cooldown: {durable_reason}")
            assert f"{durable_wait}s left" in verdict.reason
        if "authentication_failure" in {durable_reason, limiter_reason}:
            assert pool.next_retry_at(store, IMPLEMENT, "A") is None
        else:
            assert pool.next_retry_at(store, IMPLEMENT, "A") == now + max(durable_wait, limiter_wait)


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


@pytest.mark.parametrize("block", ["paused", "denied"])
@pytest.mark.parametrize("with_limiter", [False, True])
def test_hard_block_never_schedules_a_persisted_quota_retry(tmp_path, block, with_limiter):
    from stagemesh.concurrency import ProviderLimiter

    with closing(Store(tmp_path / "cooldowns.db")) as store:
        store.migrate()
        deadline = time.time() + 600
        store.add_audit_event("provider.failure", {
            "task_id": "A", "stage": IMPLEMENT, "provider": "scripted",
            "reason": "quota_rate_limit", "retry_at": deadline,
        })
        adapter = RuntimeCommandAdapter(
            "scripted", (sys.executable,), denied="not permitted" if block == "denied" else None,
        )
        limiter = ProviderLimiter() if with_limiter else None
        if limiter is not None:
            limiter.cool_down("scripted", 60, "quota_rate_limit")
        pool = ProviderPool([adapter], {IMPLEMENT: ("scripted",)}, limiter=limiter)
        if block == "paused":
            set_provider_paused(store, "scripted", ["scripted"], paused=True)
        verdict = pool.evaluate(store, IMPLEMENT, "A")[0]
        assert not verdict.eligible
        assert verdict.reason.startswith("paused_by_operator" if block == "paused" else "not_authorized")
        assert pool.next_retry_at(store, IMPLEMENT, "A") is None

        if block == "paused":
            set_provider_paused(store, "scripted", ["scripted"], paused=False)
        else:
            pool.adapters["scripted"] = RuntimeCommandAdapter("scripted", (sys.executable,))
        assert pool.next_retry_at(store, IMPLEMENT, "A") == deadline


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
    _record_protected_delivery_scope(rig.store, "B")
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


@pytest.mark.parametrize(("recorded_stage", "next_stage"), [(IMPLEMENT, REVIEW), (REVIEW, IMPLEMENT)])
def test_legacy_quota_does_not_inherit_another_tasks_protection(tmp_path, recorded_stage, next_stage):
    with closing(Store(tmp_path / ".stagemesh" / "cooldowns.db")) as store:
        store.migrate()
        _record_protected_delivery_scope(store, "governed")
        deadline = time.time() + 86400
        store.add_audit_event("provider.failure", {
            "task_id": "governed", "stage": recorded_stage, "provider": "scripted",
            "reason": "quota_rate_limit", "retry_at": deadline,
        })
        pool = pool_for(cooldown=60)
        assert pool.evaluate(store, next_stage, "legacy", "other")[0].eligible
        assert pool.next_retry_at(store, next_stage, "legacy", "other") is None
        assert not pool.evaluate(store, recorded_stage, "legacy", "other")[0].eligible
        assert pool.next_retry_at(store, recorded_stage, "legacy", "other") == deadline


def test_available_cli_does_not_clear_the_same_providers_active_quota(tmp_path):
    path = tmp_path / ".stagemesh" / "cooldowns.db"
    now = time.time()
    with closing(Store(path)) as store:
        store.migrate()
        _record_protected_delivery_scope(store, "B")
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
    with closing(Store(tmp_path / ".stagemesh" / "cooldowns.db")) as store:
        store.migrate()
        _record_protected_delivery_scope(store, "B")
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
    with closing(Store(tmp_path / ".stagemesh" / "cooldowns.db")) as store:
        store.migrate()
        _record_protected_delivery_scope(store, "B")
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
    with closing(Store(tmp_path / ".stagemesh" / "cooldowns.db")) as store:
        store.migrate()
        _record_protected_delivery_scope(store, "A")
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
    with closing(Store(tmp_path / ".stagemesh" / "cooldowns.db")) as store:
        store.migrate()
        _record_protected_delivery_scope(store, "B")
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


def _assert_provider_wait_receipts(store, control, elapsed):
    start = store.conn.execute("SELECT id,payload FROM audit_events WHERE event_type='queue.provider_wait'").fetchall()
    finish = store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type='queue.provider_wait_finished'",
    ).fetchall()
    assert len(start) == int(control != "finite")
    if control in {"recover", "existing"}:
        completed, = finish
        assert json.loads(completed["payload"]) == {
            "task_id": "A", "stage": IMPLEMENT, "wait_event_id": start[0]["id"],
            "duration_seconds": pytest.approx(elapsed),
        }
    else:
        assert finish == []


@pytest.mark.parametrize("control", ["recover", "existing", "pause", "stop", "finite", "receipt_error"])
def test_queue_recovers_or_honors_control_during_outage(tmp_path, monkeypatch, control):
    rig = Rig(tmp_path, ["A"])
    scripted = ScriptedExecutor(rig.files)
    pool = pool_for(2 if control == "existing" else 0.2 if control in {"recover", "receipt_error"} else 60)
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
    elapsed_clock = [0.0]

    def provider_waiter(seconds):
        provider_waits.append(seconds)
        now[0] += seconds
        elapsed_clock[0] += 2 * seconds
        return False

    runner = rig.runner(PooledExecutor(pool), runner_class=QueueRunner,
                        wait_for_providers=control != "finite", clock=lambda: now[0],
                        provider_waiter=provider_waiter, provider_wait_clock=lambda: elapsed_clock[0])
    if control == "receipt_error":
        from stagemesh import parallel

        record = parallel.record_audit

        def record_with_failure(store, event, payload):
            if event == "queue.provider_wait_finished":
                raise sqlite3.OperationalError("fixture completion receipt write failure")
            return record(store, event, payload)

        monkeypatch.setattr(parallel, "record_audit", record_with_failure)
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
    _assert_provider_wait_receipts(rig.store, control, 2 * sum(provider_waits))
    if control in {"recover", "existing", "receipt_error"}:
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


def test_three_provider_quota_cohort_reopens_at_the_first_known_reset(tmp_path, monkeypatch):
    names = ("fixture-primary", "fixture-secondary", "fixture-tertiary")
    adapters = [RuntimeCommandAdapter(name, (sys.executable, "-c", name)) for name in names]
    pool = ProviderPool(adapters, {IMPLEMENT: names}, log=ProviderLog(echo=False))
    database = tmp_path / "quota-ledger.db"
    observed = [time.time()]
    resets = (observed[0] + 7 * 86400, observed[0] + 2 * 86400, observed[0] + 4 * 86400)
    monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: observed[0], monotonic=time.monotonic))

    def eligible(store):
        return tuple(item.provider for item in pool.evaluate(store, IMPLEMENT, "A") if item.eligible)

    with closing(Store(database)) as store:
        store.migrate()
        store.upsert_task("fixture", source_id="A")
        assert eligible(store) == names
        for index, (name, reset) in enumerate(zip(names, resets, strict=True)):
            store.add_audit_event("provider.failure", {
                "task_id": "A", "stage": IMPLEMENT, "provider": name,
                "reason": "quota_rate_limit", "retry_at": reset,
            })
            assert eligible(store) == names[index + 1:]
        assert pool.next_retry_at(store, IMPLEMENT, "A") == resets[1]

    # A fresh pool must reconstruct the deadline from the Store alone.
    pool = ProviderPool(adapters, {IMPLEMENT: names}, log=ProviderLog(echo=False))
    with closing(Store(database)) as store:
        before = list(store.conn.iterdump())
        observed[0] = resets[1] - 0.01
        assert eligible(store) == ()
        assert pool.next_retry_at(store, IMPLEMENT, "A") == resets[1]
        observed[0] = resets[1]
        assert eligible(store) == ("fixture-secondary",)
        assert pool.next_retry_at(store, IMPLEMENT, "A") == resets[2]
        assert list(store.conn.iterdump()) == before


def test_review_reserved_cli_is_not_pulled_into_an_exhausted_coding_pool(tmp_path, monkeypatch):
    builder = RuntimeCommandAdapter("fixture-builder", (sys.executable, "-c", "builder"), capabilities=("code", "review"))
    backup = RuntimeCommandAdapter("fixture-backup", (str(tmp_path / "missing-backup-cli"),))
    reserve = RuntimeCommandAdapter("fixture-review-reserve", (sys.executable, "-c", "review"), capabilities=("code", "review"))
    routing = {IMPLEMENT: (builder.name, backup.name), REVIEW: (builder.name, reserve.name)}
    pool = ProviderPool([builder, backup, reserve], routing, require_independent=True, log=ProviderLog(echo=False))
    now = time.time()
    builder_reset, backup_reset = now + 7 * 86400, now + 3600
    monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    with closing(Store(tmp_path / "reserve-ledger.db")) as store:
        store.migrate()
        store.upsert_task("fixture", source_id="A")

        # Before exhaustion, the coding provider remains ineligible to review its own candidate.
        candidates = pool.evaluate(store, REVIEW, "A", builder.name)
        assert [(v.provider, v.eligible) for v in candidates] == [(builder.name, False), (reserve.name, True)]
        assert candidates[0].reason.startswith("not_independent")
        for provider, deadline in [(builder, builder_reset), (backup, backup_reset)]:
            store.add_audit_event("provider.failure", {
                "task_id": "A", "stage": IMPLEMENT, "provider": provider.name,
                "reason": "quota_rate_limit", "retry_at": deadline,
            })

        before = list(store.conn.iterdump())
        assert [(v.provider, v.eligible) for v in pool.evaluate(store, IMPLEMENT, "A")] == [
            (builder.name, False), (backup.name, False),
        ]
        assert pool.next_retry_at(store, IMPLEMENT, "A") == builder_reset
        assert [v.provider for v in pool.evaluate(store, REVIEW, "A", builder.name) if v.eligible] == [reserve.name]
        assert pool.next_retry_at(store, REVIEW, "A", builder.name) is None
        assert list(store.conn.iterdump()) == before
