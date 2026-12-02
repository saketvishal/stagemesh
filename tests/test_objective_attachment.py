from __future__ import annotations

import json

import pytest
from test_accountable_planning_approval import Lifecycle
from test_objective_governance import _challenge, _plan

from stagemesh import objective_attachment as attachment
from stagemesh.objective_governance import save_objective_challenge, save_objective_plan


@pytest.fixture
def objective(tmp_path):
    lifecycle = Lifecycle(tmp_path)
    config_path = lifecycle.root / ".stagemesh/config.json"
    config = json.loads(config_path.read_text())
    config["github"] = {"owner": "fixture", "repo": "project"}
    config_path.write_text(json.dumps(config), encoding="utf-8")
    lifecycle.approve()
    payload = _plan()
    payload["tasks"][-1]["id"] = lifecycle.task_id
    plan, _ = save_objective_plan(lifecycle.store, lifecycle.root, payload)
    save_objective_challenge(lifecycle.store, lifecycle.root, _challenge(plan), plan)
    yield lifecycle
    lifecycle.store.close()


def test_attachment_is_accountable_immutable_and_idempotent(objective):
    first = attachment.attach_objective(objective.store, objective.root, objective.task_id, "OBJ-1")
    assert first["version"] == 2
    assert first["workload_selection_digest"] is None
    assert first["previous_attachment_digest"] is None
    assert first["approver_id"] == "owner:example"
    assert attachment.current_attachment(objective.store, objective.root, objective.task_id) == first
    assert attachment.attach_objective(objective.store, objective.root, objective.task_id, "OBJ-1") == first
    assert objective.store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type=?", (attachment.ATTACHMENT_EVENT,)).fetchone()[0] == 1


def test_provider_process_cannot_attach(objective, monkeypatch):
    monkeypatch.setenv("STAGEMESH_PROVIDER_PROCESS", "1")
    with pytest.raises(attachment.ObjectiveAttachmentError, match="operator"):
        attachment.attach_objective(objective.store, objective.root, objective.task_id, "OBJ-1")


def test_no_attachment_preserves_non_objective_path(objective):
    assert attachment.current_attachment(objective.store, objective.root, objective.task_id) is None


def attach(obj, **kwargs):
    return attachment.attach_objective(obj.store, obj.root, obj.task_id, "OBJ-1", **kwargs)


def current(obj):
    return attachment.current_attachment(obj.store, obj.root, obj.task_id)


def receipts(obj):
    return [json.loads(row[0]) for row in obj.store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid", (attachment.ATTACHMENT_EVENT,))]


def projection_path(obj, record):
    return attachment._directory(obj.root, obj.task_id) / (record["attachment_digest"] + ".json")


def change_approved_baseline(obj):
    from test_accountable_planning_approval import CONTRACT, _spec
    new_baseline = "d" * 40
    # Simulate a separately authorized task-identity repair; the attachment
    # command itself has no permission to mutate the frozen task identity.
    obj.store.conn.execute("UPDATE task_baselines SET baseline_sha=? WHERE task_id=?", (new_baseline, obj.task_id))
    obj.store.conn.execute("UPDATE task_contracts SET baseline_sha=? WHERE task_id=?", (new_baseline, obj.task_id))
    obj.store.conn.commit()
    obj.store.bind_task_contract(obj.task_id, new_baseline, 1, CONTRACT, "{}")
    spec = _spec()
    spec["baseline_sha"] = new_baseline
    obj.write_plan(spec)
    obj.approve()


def test_stale_binding_requires_explicit_predecessor_and_preserves_complete_chain(objective):
    first = attach(objective)
    original = projection_path(objective, first).read_bytes()
    change_approved_baseline(objective)
    with pytest.raises(attachment.ObjectiveAttachmentError, match="stale"):
        current(objective)
    with pytest.raises(attachment.ObjectiveAttachmentError, match="predecessor_required"):
        attach(objective)
    second = attach(objective, expected_attachment=first["attachment_digest"])
    assert second["previous_attachment_digest"] == first["attachment_digest"]
    assert second["previous_receipt_digest"] == receipts(objective)[0]["receipt_digest"]
    assert second["baseline_sha"] == "d" * 40
    assert projection_path(objective, first).read_bytes() == original
    assert current(objective) == second
    assert attach(objective) == second
    assert len(receipts(objective)) == 2
    with pytest.raises(attachment.ObjectiveAttachmentError, match="predecessor_changed"):
        attach(objective, expected_attachment=first["attachment_digest"])


@pytest.mark.parametrize("change", ["version", "bool_version", "extra", "digest", "missing", "duplicate_key"])
def test_malformed_projection_never_becomes_unconfigured(objective, change):
    record = attach(objective)
    path = projection_path(objective, record)
    payload = dict(record)
    if change == "version":
        payload["version"] = 1
    elif change == "bool_version":
        payload["version"] = True
    elif change == "extra":
        payload["override"] = True
    elif change == "digest":
        payload["baseline_sha"] = "f" * 40
    elif change == "missing":
        payload.pop("task_id")
    if change == "duplicate_key":
        path.write_text('{"version":2,' + json.dumps(payload)[1:], encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(attachment.ObjectiveAttachmentError):
        current(objective)
    with pytest.raises(attachment.ObjectiveAttachmentError):
        attach(objective)
    assert len(receipts(objective)) == 1


@pytest.mark.parametrize("change", ["missing", "duplicate", "malformed_scope", "wrong_metadata"])
def test_receipt_history_cannot_be_ignored_or_replaced(objective, change):
    attach(objective)
    if change == "missing":
        objective.store.conn.execute("DELETE FROM audit_events WHERE event_type=?", (attachment.ATTACHMENT_EVENT,))
        objective.store.conn.commit()
    elif change == "duplicate":
        objective.store.add_audit_event(attachment.ATTACHMENT_EVENT, receipts(objective)[0])
    elif change == "malformed_scope":
        objective.store.add_audit_event(attachment.ATTACHMENT_EVENT, {"version": 2})
    else:
        record = receipts(objective)[0]
        record["recorded_at"] = "2026-02-31T00:00:00Z"
        objective.store.add_audit_event(attachment.ATTACHMENT_EVENT, record)
    with pytest.raises(attachment.ObjectiveAttachmentError):
        current(objective)
    with pytest.raises(attachment.ObjectiveAttachmentError):
        attach(objective)


@pytest.mark.parametrize("kind", ["projection", "partial_temp"])
def test_operator_retry_recovers_only_receipted_leaf_after_interruption(objective, monkeypatch, kind):
    writer = attachment._write_projection
    def interrupt(project, task, receipt):
        if kind == "partial_temp":
            pending = project / ".stagemesh" / ("objective-attachment-" + receipt["receipt_id"] + ".tmp")
            pending.write_text(attachment._canonical(attachment._projection(receipt))[:20], encoding="utf-8")
        raise OSError("simulated interruption")
    monkeypatch.setattr(attachment, "_write_projection", interrupt)
    with pytest.raises(OSError, match="interruption"):
        attach(objective)
    assert len(receipts(objective)) == 1
    with pytest.raises(attachment.ObjectiveAttachmentError, match="projection_missing"):
        current(objective)
    monkeypatch.setattr(attachment, "_write_projection", writer)
    restored = attach(objective)
    assert restored["receipt_id"] == receipts(objective)[0]["receipt_id"]
    assert current(objective) == restored
    assert len(receipts(objective)) == 1


def test_missing_historical_projection_is_not_repaired_by_supersession(objective):
    first = attach(objective)
    change_approved_baseline(objective)
    second = attach(objective, expected_attachment=first["attachment_digest"])
    projection_path(objective, first).unlink()
    with pytest.raises(attachment.ObjectiveAttachmentError, match="projection_missing"):
        attach(objective, expected_attachment=second["attachment_digest"])
    assert len(receipts(objective)) == 2


def test_forked_receipt_chain_is_refused(objective):
    first = attach(objective)
    previous = receipts(objective)[0]
    change_approved_baseline(objective)
    attach(objective, expected_attachment=first["attachment_digest"])
    bindings = attachment._current_bindings(objective.store, objective.root, objective.task_id, "OBJ-1")
    bindings["baseline_sha"] = "e" * 40
    fork = attachment._new_receipt(bindings, previous)
    objective.store.add_audit_event(attachment.ATTACHMENT_EVENT, fork)
    with pytest.raises(attachment.ObjectiveAttachmentError, match="fork"):
        current(objective)


@pytest.mark.parametrize("mutation", ["authority", "approval", "repository", "plan_receipt", "challenge_receipt"])
def test_current_attachment_revalidates_protected_authority(objective, mutation):
    attach(objective)
    config_path = objective.root / ".stagemesh/config.json"
    config = json.loads(config_path.read_text())
    if mutation == "authority":
        config["planning_gate"]["approval_authority"]["approver_id"] = "another-owner"
        config_path.write_text(json.dumps(config), encoding="utf-8")
    elif mutation == "repository":
        config["github"]["repo"] = "another-repo"
        config_path.write_text(json.dumps(config), encoding="utf-8")
    elif mutation == "approval":
        (objective.root / ".stagemesh/planning" / (objective.task_id + ".approval.json")).unlink()
    else:
        event = "objective.plan_recorded" if mutation == "plan_receipt" else "objective.challenge_recorded"
        objective.store.conn.execute("DELETE FROM audit_events WHERE event_type=?", (event,))
        objective.store.conn.commit()
    with pytest.raises(attachment.ObjectiveAttachmentError):
        current(objective)


@pytest.mark.parametrize("status", ["FAILED", "SUCCEEDED"])
def test_approver_cannot_be_any_recorded_implementer(objective, status):
    from stagemesh.domain import ExecutionKind, ExecutionStatus
    component = objective.store.upsert_task("component", source_id="implement")
    execution = objective.store.start_execution(task_id=component, claim_id=None, kind=ExecutionKind.IMPLEMENTATION)
    objective.store.finish_execution(execution, ExecutionStatus(status), actor="OWNER:EXAMPLE")
    with pytest.raises(attachment.ObjectiveAttachmentError, match="role_conflict"):
        attach(objective)
    assert not receipts(objective)


def test_missing_component_execution_identity_blocks(objective):
    from stagemesh.domain import ExecutionKind, ExecutionStatus
    component = objective.store.upsert_task("component", source_id="implement")
    execution = objective.store.start_execution(task_id=component, claim_id=None, kind=ExecutionKind.IMPLEMENTATION)
    objective.store.finish_execution(execution, ExecutionStatus.FAILED)
    with pytest.raises(attachment.ObjectiveAttachmentError, match="identity_missing"):
        attach(objective)


def test_active_claim_blocks_attachment_before_receipt(objective):
    objective.store.acquire_claim(objective.task_id, "worker")
    with pytest.raises(attachment.ObjectiveAttachmentError, match="execution_active"):
        attach(objective)
    assert not receipts(objective)


def test_reopen_preserves_attachment_and_does_not_reissue_receipt(objective):
    from stagemesh.persistence import Store
    original = attach(objective)
    path = objective.store.db_path
    objective.store.close()
    objective.store = Store(path)
    assert current(objective) == original
    assert attach(objective) == original
    assert len(receipts(objective)) == 1


def test_dispatch_lock_blocks_second_writer_without_new_receipt(objective):
    from pathlib import Path
    from stagemesh.stage_dispatch import stage_dispatch_lock
    with stage_dispatch_lock(Path(objective.store.db_path), objective.task_id).hold("other-runner"):
        with pytest.raises(attachment.ObjectiveAttachmentError, match="dispatch_busy"):
            attach(objective)
    assert not receipts(objective)
    assert attach(objective) == current(objective)


def test_cli_attaches_using_only_protected_authority(objective, capsys):
    from stagemesh.cli import main
    assert main(["--project", str(objective.root), "attach-objective", "--task", objective.task_id, "--objective", "OBJ-1", "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["approver_id"] == "owner:example"
    assert output["attachment_digest"] == current(objective)["attachment_digest"]


@pytest.mark.parametrize("override", ["--approver-id", "--authority-digest", "--workload-selection-digest", "--plan-digest"])
def test_cli_cannot_override_protected_attachment_fields(objective, override):
    from stagemesh.cli import main
    with pytest.raises(SystemExit):
        main(["--project", str(objective.root), "attach-objective", "--task", objective.task_id, "--objective", "OBJ-1", override, "forged"])
    assert not receipts(objective)


def test_symlink_projection_is_never_followed(objective, tmp_path):
    from stagemesh.objective_governance import ObjectiveGovernanceError
    record = attach(objective)
    path = projection_path(objective, record)
    outside = tmp_path / "outside.json"
    path.rename(outside)
    try:
        path.symlink_to(outside)
    except OSError:
        pytest.skip("host does not permit symlink creation")
    before = outside.read_bytes()
    with pytest.raises(ObjectiveGovernanceError, match="symlink"):
        current(objective)
    assert outside.read_bytes() == before


def test_wrong_project_store_cannot_mint_attachment(objective, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(attachment.ObjectiveAttachmentError, match="store_project_mismatch"):
        attachment.attach_objective(objective.store, other, objective.task_id, "OBJ-1")
    assert not receipts(objective)


def test_multiple_terminal_tasks_are_refused(objective):
    payload = _plan(objective_id="OBJ-2")
    payload["tasks"][-1].update(id=objective.task_id, dependencies=[])
    plan, _ = save_objective_plan(objective.store, objective.root, payload)
    save_objective_challenge(objective.store, objective.root, _challenge(plan), plan)
    with pytest.raises(attachment.ObjectiveAttachmentError, match="unique_terminal"):
        attachment.attach_objective(objective.store, objective.root, objective.task_id, "OBJ-2")
    assert not receipts(objective)


def test_task_cannot_be_repointed_to_another_objective(objective):
    first = attach(objective)
    payload = _plan(objective_id="OBJ-2")
    payload["tasks"][-1]["id"] = objective.task_id
    plan, _ = save_objective_plan(objective.store, objective.root, payload)
    save_objective_challenge(objective.store, objective.root, _challenge(plan), plan)
    with pytest.raises(attachment.ObjectiveAttachmentError, match="repointed"):
        attachment.attach_objective(objective.store, objective.root, objective.task_id, "OBJ-2", expected_attachment=first["attachment_digest"])
    assert current(objective) == first


def test_real_frozen_workload_is_bound_and_removal_never_becomes_legacy(tmp_path):
    from autonomy_support import contract_binding_args
    from test_accountable_planning_approval import _gate_config, _spec
    from test_run_ready import _register_workload_task
    from test_workload_preflight import _full_fixture
    from stagemesh.workload_preflight import WorkloadPreflightError, freeze_workload_selection, preflight_workload, workload_identity

    fixture = _full_fixture(tmp_path)
    obj = Lifecycle.__new__(Lifecycle)
    obj.store, obj.root, obj.task_id = fixture.store, fixture.project, "task-0"
    try:
        _register_workload_task(obj.store, obj.task_id, "1000")
        selection = workload_identity(preflight_workload(obj.root, obj.store), obj.task_id)
        freeze_workload_selection(obj.root, obj.store, obj.task_id, selection)
        contract = json.loads((obj.root / ".stagemesh/contracts/task-0.json").read_text())
        version, digest, canonical = contract_binding_args(contract)
        obj.store.set_task_baseline(obj.task_id, fixture.base)
        obj.store.bind_task_contract(obj.task_id, fixture.base, version, digest, canonical)
        config = {"github": {"owner": "fixture", "repo": "project"}, "planning_gate": _gate_config()}
        (obj.root / ".stagemesh/config.json").write_text(json.dumps(config), encoding="utf-8")
        (obj.root / ".stagemesh/planning").mkdir()
        spec = _spec()
        spec.update(contract_hash=digest, baseline_sha=fixture.base)
        obj.write_plan(spec)
        obj.approve()
        payload = _plan()
        payload["tasks"][-1]["id"] = obj.task_id
        plan, _ = save_objective_plan(obj.store, obj.root, payload)
        save_objective_challenge(obj.store, obj.root, _challenge(plan), plan)
        record = attach(obj)
        assert record["workload_selection_digest"] == attachment._digest({"task_id": obj.task_id, **selection})
        fixture.path.unlink()
        with pytest.raises(WorkloadPreflightError):
            current(obj)
        with pytest.raises(WorkloadPreflightError):
            attach(obj, expected_attachment=record["attachment_digest"])
        assert len(receipts(obj)) == 1
    finally:
        obj.store.close()


def test_interrupted_supersession_reuses_original_compare_and_swap(objective, monkeypatch):
    first = attach(objective)
    change_approved_baseline(objective)
    writer = attachment._write_projection
    with monkeypatch.context() as scoped:
        scoped.setattr(attachment, "_write_projection", lambda *args: (_ for _ in ()).throw(OSError("interrupted")))
        with pytest.raises(OSError, match="interrupted"):
            attach(objective, expected_attachment=first["attachment_digest"])
    assert len(receipts(objective)) == 2
    second = attach(objective, expected_attachment=first["attachment_digest"])
    assert second["receipt_id"] == receipts(objective)[1]["receipt_id"]
    assert current(objective) == second
    assert len(receipts(objective)) == 2
    assert attachment._write_projection is writer
    with pytest.raises(attachment.ObjectiveAttachmentError, match="predecessor_changed"):
        attach(objective, expected_attachment=first["attachment_digest"])


@pytest.mark.parametrize("record", ["candidate", "review", "review_role", "provider", "implementer_only", "malformed_review"])
def test_approver_conflicts_in_non_execution_records_cannot_be_ignored(objective, record):
    from stagemesh.domain import EvidenceKind, EvidenceStatus
    component = objective.store.upsert_task("component", source_id="implement")
    if record == "candidate":
        objective.store.add_candidate(component, "a" * 40, "OWNER:EXAMPLE", durable_handoff=True)
    else:
        payload = {"implementer_provider": "builder", "review_provider": "reviewer"}
        if record == "review":
            payload["review_provider"] = "OWNER:EXAMPLE"
        elif record == "review_role":
            payload["review_roles"] = {"normal": {"provider": "OWNER:EXAMPLE"}}
        elif record == "provider":
            payload = {"provider": "OWNER:EXAMPLE", "implementer_provider": "builder"}
        elif record == "implementer_only":
            payload = {"implementer_provider": "builder"}
        else:
            payload = {}
        objective.store.add_evidence(component, "a" * 40, EvidenceKind.REVIEW, EvidenceStatus.FAILED, payload)
    with pytest.raises(attachment.ObjectiveAttachmentError, match="role_conflict|identity_missing"):
        attach(objective)
    assert not receipts(objective)


@pytest.mark.parametrize("changed", ["digest", "removed"])
def test_digest_verifies_the_report_it_uses_before_minting_authority(objective, monkeypatch, changed):
    from stagemesh.workload_preflight import WorkloadPreflightError
    frozen = {"task_id": objective.task_id, "snapshot_digest": "a" * 64, "base_revision": "b" * 40,
              "change_id": "change-0", "manifest_blob": "c" * 40}
    objective.store.add_audit_event("workload_preflight.selection", frozen)
    report = {"configured": True, "ok": True, "snapshot_digest": "e" * 64, "base_revision": "b" * 40,
              "admissions": {objective.task_id: {"change_id": "change-0"}}, "manifest_blobs": {"change-0": "c" * 40}}
    if changed == "removed":
        report = {"configured": False, "ok": True}
    monkeypatch.setattr(attachment, "preflight_workload", lambda *args: report)
    with pytest.raises(WorkloadPreflightError, match="changed|missing"):
        attach(objective)
    assert not receipts(objective)


def test_attachment_digest_and_frozen_guard_share_one_snapshot(objective, monkeypatch):
    frozen = {"task_id": objective.task_id, "snapshot_digest": "a" * 64, "base_revision": "b" * 40,
              "change_id": "change-0", "manifest_blob": "c" * 40}
    objective.store.add_audit_event("workload_preflight.selection", frozen)
    report = {"configured": True, "ok": True, "snapshot_digest": "a" * 64, "base_revision": "b" * 40,
              "admissions": {objective.task_id: {"change_id": "change-0"}}, "manifest_blobs": {"change-0": "c" * 40}}
    observations = []
    real_guard = attachment.frozen_workload_selection_problem
    def guard(project, store, task, *, report):
        observations.append(report)
        return real_guard(project, store, task, report=report)
    monkeypatch.setattr(attachment, "preflight_workload", lambda *args: report)
    monkeypatch.setattr(attachment, "frozen_workload_selection_problem", guard)
    assert attachment._workload_digest(objective.store, objective.root, objective.task_id) == attachment._digest(frozen)
    assert observations == [report]
