from __future__ import annotations

import copy
import json

import pytest
from test_outbound_lifecycle import MergedPRTransport, _published_done_task

from stagemesh import exact_delivery
from stagemesh.delivery_state import record_publication, task_delivery
from stagemesh.github import GitHubClient
from stagemesh.outbound_lifecycle import sync_outbound_outcomes
from stagemesh.task_sources import GitHubOutboundSync


def _policy(task, candidate):
    return {
        "version": 1, "task_id": task, "candidate_sha": candidate,
        "repository": "o/r", "base": "main", "mode": "pr_only",
        "required_checks": ["check"], "check_app_id": 42,
        "merger": "owner", "workload_selection_digest": "a" * 64,
        "contract_binding": {"contract_digest": "b" * 64},
    }


class ExactTransport(MergedPRTransport):
    def __init__(self, candidate, **kwargs):
        super().__init__(candidate, **kwargs)
        self.check_name = "check"
        self.app_id = 42

    def request(self, method, path, body=None):
        status, headers, payload = super().request(method, path, body)
        if isinstance(payload, dict) and "check_runs" in payload:
            for run in payload["check_runs"]:
                run.update(name=self.check_name, app={"id": self.app_id}, id=1, check_suite={"id": 10})
        return status, headers, payload


@pytest.fixture
def governed(tmp_path, monkeypatch):
    store, task, candidate = _published_done_task(tmp_path)
    # This fixture isolates delivery from already-qualified workload/contract
    # parsing. Separate integration cases exercise the real authority collector.
    policy = _policy(task, candidate)
    store.conn.execute("DELETE FROM audit_events WHERE event_type='delivery.pr_published'")
    store.conn.commit()
    monkeypatch.setattr(exact_delivery, "required", lambda *args, **kwargs: True)
    monkeypatch.setattr(exact_delivery, "current_policy", lambda *args, **kwargs: copy.deepcopy(policy))
    frozen = exact_delivery.prepare_publication(store, task, candidate, "main")
    # Publication occurs only after the exact authority was frozen.
    record_publication(store, task, "https://github.com/o/r/pull/236", candidate, "main", delivery_policy=frozen)
    transport = ExactTransport(candidate)
    sync = GitHubOutboundSync(store, GitHubClient("o", "r", transport), approver_id="github:owner")
    return store, task, candidate, policy, transport, sync


def test_exact_external_merge_checks_policy_and_closes_once(governed):
    store, task, _, _, transport, sync = governed
    for _ in range(2):
        sync_outbound_outcomes(store, sync, frozenset({"github"}), [store.get_task(task)], {})
    assert task_delivery(store, task).state == "MERGED"
    assert len(transport.calls("PATCH")) == 1
    assert any("check-runs" in path for method, path, _ in transport.requests if method == "GET")


@pytest.mark.parametrize("change", ["missing", "failure", "wrong_name", "wrong_app", "wrong_actor", "changed_head"])
def test_governed_merge_refuses_host_mismatch(governed, change):
    store, task, _, _, transport, sync = governed
    if change in {"missing", "failure"}:
        transport.checks = change
    elif change == "wrong_name":
        transport.check_name = "unrelated-green"
    elif change == "wrong_app":
        transport.app_id = 999
    elif change == "wrong_actor":
        transport.merged_by = "someone-else"
    else:
        transport.head = "a" * 40
    for _ in range(2):
        sync_outbound_outcomes(store, sync, frozenset({"github"}), [store.get_task(task)], {})
    assert task_delivery(store, task).state != "MERGED"
    assert not transport.calls("PATCH")
    if change == "changed_head":
        assert store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='delivery.head_diverged'").fetchone()[0] == 1


def test_cached_merged_state_does_not_bypass_current_checks(governed):
    store, task, _, _, transport, sync = governed
    assert sync.reconcile_merged(task)
    transport.checks = "missing"
    sync_outbound_outcomes(store, sync, frozenset({"github"}), [store.get_task(task)], {})
    assert not transport.calls("PATCH")


@pytest.mark.parametrize("field", ["required_checks", "merger", "workload_selection_digest", "contract_binding", "base"])
def test_current_authority_drift_cannot_reuse_frozen_policy(governed, field):
    store, task, candidate, policy, transport, sync = governed
    policy[field] = ["other"] if field == "required_checks" else "changed"
    assert not sync.reconcile_merged(task)
    with pytest.raises(exact_delivery.ExactDeliveryError):
        exact_delivery.prepare_publication(store, task, candidate, "main")
    assert not transport.calls("PATCH")


def test_policy_freeze_is_idempotent_and_survives_reopen(governed):
    from stagemesh.persistence import Store

    store, task, candidate, policy, _, _ = governed
    reopened = Store(store.db_path)
    try:
        assert exact_delivery.prepare_publication(reopened, task, candidate, "main") == policy
        assert store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='delivery.policy_frozen'").fetchone()[0] == 1
    finally:
        reopened.close()


def test_governed_publication_requires_exact_head_and_frozen_policy(governed):
    store, task, candidate, _, _, _ = governed
    with pytest.raises(exact_delivery.ExactDeliveryError):
        record_publication(store, task, "https://github.com/o/r/pull/237", "d" * 40, "main", task_candidate_sha=candidate)


def test_conflicting_publication_history_is_not_latest_wins(governed):
    store, task, candidate, policy, _, sync = governed
    changed = copy.deepcopy(policy)
    changed["required_checks"] = ["unrelated-green"]
    store.add_audit_event("delivery.pr_published", {
        "task_id": task, "candidate_sha": candidate, "head_sha": candidate,
        "repository": "o/r", "base": "main", "pr_url": "https://github.com/o/r/pull/236",
        "delivery_policy": changed,
    })
    assert not sync.reconcile_merged(task)
    assert task_delivery(store, task).state != "MERGED"


def test_corrupt_frozen_policy_refuses_instead_of_overwriting(governed):
    store, task, candidate, _, _, sync = governed
    store.add_audit_event("delivery.policy_frozen", {"task_id": task, "candidate_sha": candidate, "policy": {}})
    assert not sync.reconcile_merged(task)
    with pytest.raises(exact_delivery.ExactDeliveryError):
        exact_delivery.prepare_publication(store, task, candidate, "main")


def test_repeated_exact_publication_is_idempotent(governed):
    store, task, candidate, policy, _, _ = governed
    record_publication(store, task, "https://github.com/o/r/pull/236", candidate, "main", delivery_policy=policy)
    assert store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='delivery.pr_published'").fetchone()[0] == 1


def test_duplicate_receipt_keys_refuse(governed):
    store, task, candidate, policy, _, sync = governed
    raw = json.dumps({"task_id": task, "candidate_sha": candidate})[:-1] + ',"policy":{},"policy":' + json.dumps(policy) + '}'
    with store.conn:
        store.conn.execute("UPDATE audit_events SET payload=? WHERE event_type='delivery.policy_frozen'", (raw,))
    assert not sync.reconcile_merged(task)
    with pytest.raises(exact_delivery.ExactDeliveryError):
        exact_delivery.prepare_publication(store, task, candidate, "main")


def test_missing_candidate_in_authority_history_cannot_be_replaced(governed):
    store, task, candidate, policy, _, sync = governed
    with store.conn:
        store.conn.execute("UPDATE audit_events SET payload=? WHERE event_type='delivery.policy_frozen'",
                           (json.dumps({"task_id": task, "policy": policy}),))
    assert not sync.reconcile_merged(task)
    with pytest.raises(exact_delivery.ExactDeliveryError):
        exact_delivery.prepare_publication(store, task, candidate, "main")
    assert store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='delivery.policy_frozen'").fetchone()[0] == 1


@pytest.mark.parametrize("field,value", [("version", True), ("version", 1.0), ("check_app_id", True)])
def test_policy_json_types_must_match_current_typed_authority(governed, field, value):
    store, task, candidate, _, _, sync = governed
    with store.conn:
        for row in store.conn.execute("SELECT rowid,payload,event_type FROM audit_events WHERE event_type IN ('delivery.policy_frozen','delivery.pr_published')").fetchall():
            payload = json.loads(row["payload"])
            key = "policy" if row["event_type"] == "delivery.policy_frozen" else "delivery_policy"
            payload[key][field] = value
            store.conn.execute("UPDATE audit_events SET payload=? WHERE rowid=?", (json.dumps(payload), row["rowid"]))
    assert not sync.reconcile_merged(task)
    with pytest.raises(exact_delivery.ExactDeliveryError):
        exact_delivery.prepare_publication(store, task, candidate, "main")


@pytest.mark.parametrize("mutation", ["wrong_pr", "wrong_merge", "missing_pr", "missing_merge", "missing_candidate", "missing_checks", "duplicate", "conflict"])
def test_merge_receipt_must_be_complete_unique_and_bound_to_current_observation(governed, mutation):
    store, task, _, _, _, sync = governed
    assert sync.reconcile_merged(task)
    row = store.conn.execute("SELECT rowid,payload FROM audit_events WHERE event_type='delivery.pr_merged_observed'").fetchone()
    payload = json.loads(row["payload"])
    if mutation == "wrong_pr":
        payload["pr"] = 999
    elif mutation == "wrong_merge":
        payload["merge_commit_sha"] = "not-a-sha"
    elif mutation.startswith("missing_"):
        key = {"missing_pr": "pr", "missing_merge": "merge_commit_sha", "missing_candidate": "candidate_sha", "missing_checks": "hosted_checks"}[mutation]
        del payload[key]
    elif mutation == "conflict":
        payload["merge_commit_sha"] = "f" * 40
    if mutation in {"duplicate", "conflict"}:
        store.add_audit_event("delivery.pr_merged_observed", payload)
    else:
        with store.conn:
            store.conn.execute("UPDATE audit_events SET payload=? WHERE rowid=?", (json.dumps(payload), row["rowid"]))
    assert task_delivery(store, task).state != "MERGED"
    assert not sync.reconcile_merged(task)


def test_conflicting_publication_blocks_before_hosting(governed):
    store, task, candidate, _, _, _ = governed
    row = store.conn.execute("SELECT payload FROM audit_events WHERE event_type='delivery.pr_published'").fetchone()
    payload = json.loads(row[0])
    payload["pr_url"] = "https://github.com/o/r/pull/999"
    store.add_audit_event("delivery.pr_published", payload)
    with pytest.raises(exact_delivery.ExactDeliveryError):
        exact_delivery.prepare_publication(store, task, candidate, "main")


@pytest.mark.parametrize("publication", [False, True])
def test_concurrent_receipt_writers_reuse_one_verified_observation(governed, publication):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from stagemesh.persistence import Store

    store, task, candidate, policy, _, _ = governed
    barrier = Barrier(2)
    if publication:
        with store.conn:
            store.conn.execute("DELETE FROM audit_events WHERE event_type='delivery.pr_published'")

    class ConcurrentTransport(ExactTransport):
        def request(self, method, path, body=None):
            response = super().request(method, path, body)
            if "check-runs" in path:
                barrier.wait(timeout=10)
            return response

    def write():
        own = Store(store.db_path)
        try:
            if publication:
                barrier.wait(timeout=10)
                record_publication(own, task, "https://github.com/o/r/pull/236", candidate, "main", delivery_policy=policy)
                return True
            sync = GitHubOutboundSync(own, GitHubClient("o", "r", ConcurrentTransport(candidate)), approver_id="github:owner")
            return sync.reconcile_merged(task)
        finally:
            own.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: write(), range(2)))
    assert results == [True, True]
    event = "delivery.pr_published" if publication else "delivery.pr_merged_observed"
    assert store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type=?", (event,)).fetchone()[0] == 1
    assert task_delivery(store, task).state == ("PUBLISHED" if publication else "MERGED")


def test_unconfigured_legacy_publication_stays_available(tmp_path):
    store, task, candidate = _published_done_task(tmp_path)
    assert exact_delivery.prepare_publication(store, task, candidate, "main") is None
    row = store.conn.execute("SELECT payload FROM audit_events WHERE event_type='delivery.pr_published'").fetchone()
    assert "delivery_policy" not in json.loads(row[0])


def test_real_frozen_workload_and_contract_bind_external_delivery(tmp_path, monkeypatch):
    from autonomy_support import add_passing_evidence, contract_binding_args
    from test_run_ready import _register_workload_task
    from test_workload_preflight import _full_fixture

    from stagemesh.domain import EvidenceKind, EvidenceStatus, Stage
    from stagemesh.git import GitWorkspace
    from stagemesh.workload_preflight import freeze_workload_selection, preflight_workload, workload_identity

    fixture = _full_fixture(tmp_path)
    store, task = fixture.store, "task-0"
    _register_workload_task(store, task, "1000")
    selection = workload_identity(preflight_workload(fixture.project, store), task)
    freeze_workload_selection(fixture.project, store, task, selection)
    target = fixture.project / "generated/ts.test.js"
    target.parent.mkdir(exist_ok=True)
    target.write_text("// synthetic candidate\n", encoding="utf-8")
    git = GitWorkspace(fixture.project)
    git.run("add", "--", "generated/ts.test.js")
    git.run("commit", "-m", "synthetic candidate")
    candidate = git.run("rev-parse", "HEAD").stdout.strip()
    git.run("checkout", "--detach", fixture.base)
    contract = json.loads((fixture.project / ".stagemesh/contracts/task-0.json").read_text())
    version, contract_hash, canonical = contract_binding_args(contract)
    store.set_task_baseline(task, fixture.base)
    store.add_candidate(task, candidate, "codex", durable_handoff=True)
    store.bind_contract(task, candidate, fixture.base, version, contract_hash, canonical)
    add_passing_evidence(store, task, candidate, baseline=fixture.base, contract=contract)
    binding = {"contract_version": version, "contract_hash": contract_hash, "baseline_sha": fixture.base, "candidate_sha": candidate}
    store.add_evidence(task, candidate, EvidenceKind.INTEGRATION, EvidenceStatus.PASSED, binding)
    store.advance_task(task, Stage.DONE)
    config = {"github": {"owner": "o", "repo": "r"}, "merging": {"required_checks": ["check"], "check_app_id": 42}}
    (fixture.project / ".stagemesh/config.json").write_text(json.dumps(config), encoding="utf-8")
    import importlib
    admission = importlib.import_module("stagemesh.workload_preflight")
    real_preflight = admission.preflight_workload
    reads = []
    def changed_second_read(*args, **kwargs):
        report = real_preflight(*args, **kwargs)
        reads.append(report)
        if len(reads) == 2:
            report["snapshot_digest"] = "e" * 64
        return report
    with monkeypatch.context() as scoped:
        scoped.setattr(admission, "preflight_workload", changed_second_read)
        policy = exact_delivery.prepare_publication(store, task, candidate, "main")
    assert len(reads) == 1  # The published digest must come from the verified report.
    assert policy["workload_selection_digest"] == exact_delivery.digest({"task_id": task, **selection})
    assert policy["contract_binding"] == binding
    record_publication(store, task, "https://github.com/o/r/pull/236", candidate, "main", delivery_policy=policy)
    transport = ExactTransport(candidate)
    sync = GitHubOutboundSync(store, GitHubClient("o", "r", transport))
    assert sync.reconcile_merged(task)
    assert task_delivery(store, task).state == "MERGED"
    fixture.path.unlink()
    assert not sync.reconcile_merged(task)
    assert task_delivery(store, task).state != "MERGED"


@pytest.mark.parametrize("batch", [False, True])
def test_wave_refuses_before_opening_pr_without_exact_publication_authority(tmp_path, monkeypatch, batch):
    from test_survivor_wave import Rig, make_store

    from stagemesh.survivor_wave import run_wave

    store, project = make_store(tmp_path, ["1", "2"] if batch else ["1"])
    rig = Rig(project)
    monkeypatch.setattr(exact_delivery, "required", lambda *args, **kwargs: True)
    if not batch:
        def refuse(*args, **kwargs):
            raise exact_delivery.ExactDeliveryError("delivery_policy_missing")
        monkeypatch.setattr(exact_delivery, "current_policy", refuse)
    report = run_wave(store, ["1", "2"] if batch else ["1"], rig.hooks(), batch_ci=batch)
    assert not rig.prs
    assert report.stopped_early
    assert not store.conn.execute("SELECT 1 FROM audit_events WHERE event_type='delivery.pr_published'").fetchone()


@pytest.mark.parametrize("mutation", ["extra_suite_failure", "rerun_failure", "wrong_head", "truncated", "duplicate", "malformed"])
def test_required_checks_cannot_hide_incomplete_or_conflicting_host_evidence(mutation):
    from stagemesh.autonomy.github_adapter import required_check_runs_ready

    run = {"id": 10, "name": "check", "head_sha": "1" * 40, "status": "completed", "conclusion": "success",
           "app": {"id": 42}, "check_suite": {"id": 1}}
    payload = {"total_count": 1, "check_runs": [run]}
    if mutation in {"extra_suite_failure", "rerun_failure", "duplicate"}:
        other = copy.deepcopy(run)
        if mutation != "duplicate":
            other.update(id=11, conclusion="failure")
        if mutation == "extra_suite_failure":
            other["check_suite"]["id"] = 2
        payload["check_runs"].append(other)
        payload["total_count"] = 2
    elif mutation == "wrong_head":
        run["head_sha"] = "2" * 40
    elif mutation == "truncated":
        payload["total_count"] = 2
    else:
        run["app"] = None
    assert not required_check_runs_ready(payload, "1" * 40, ["check"], 42)
