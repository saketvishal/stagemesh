from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from stagemesh.audit import record_audit
from stagemesh.persistence import Store, StoreValidationError
from stagemesh.postgres_store import postgres_schema_contract

TASK = "TASK-LEDGER"


def _store(path: Path) -> Store:
    store = Store(path)
    store.migrate()
    store.upsert_task("recovery ledger", source_id=TASK)
    return store


def test_budget_epochs_are_stage_scoped_and_preserve_cumulative_history(tmp_path: Path) -> None:
    store = _store(tmp_path / "state.sqlite3")
    first = store.add_task_remediation(TASK, "REVIEW", "a" * 40)
    second = store.add_task_remediation(TASK, "REVIEW", "b" * 40)
    validate = store.add_task_remediation(TASK, "VALIDATE", "c" * 40)
    assert store.clear_task_remediations(TASK, "REVIEW") == 2
    third = store.add_task_remediation(TASK, "REVIEW", "d" * 40)

    assert [store.task_remediation(item)["budget_epoch"] for item in (first, second, third)] == [0, 0, 1]
    assert store.task_remediation(validate)["budget_epoch"] == 0
    assert store.task_remediation_count(TASK, "REVIEW") == 1
    assert store.task_remediation_count(TASK, "VALIDATE") == 1
    summary = store.task_remediation_summary(TASK)
    assert summary["current_attempts"] == 2 and summary["cumulative_attempts"] == 4
    review, validation = summary["stages"]
    assert (review["stage"], review["current_epoch"], review["epoch_count"]) == ("REVIEW", 1, 2)
    assert (review["current_attempts"], review["cleared_attempts"], review["cumulative_attempts"]) == (1, 2, 3)
    assert (validation["stage"], validation["current_epoch"], validation["epoch_count"]) == ("VALIDATE", 0, 1)
    store.close()


def test_remediation_row_binds_only_to_typed_retry_evidence(tmp_path: Path) -> None:
    store = _store(tmp_path / "state.sqlite3")
    remediation_id = store.add_task_remediation(TASK, "REVIEW", "a" * 40)
    with pytest.raises(StoreValidationError, match="typed retry evidence"):
        store.bind_task_remediation_retry(remediation_id, "missing")

    retry_event_id = record_audit(
        store,
        "task.remediation_queued",
        {"task_id": TASK, "remediation_id": remediation_id, "budget_epoch": 0},
    )
    store.bind_task_remediation_retry(remediation_id, retry_event_id)
    latest = store.task_remediation_summary(TASK)["stages"][0]["latest"]
    assert latest["retry_event_id"] == retry_event_id
    assert latest["retry_state"] == "QUEUED"
    assert latest["claim_id"] is latest["execution_id"] is None
    with pytest.raises(StoreValidationError, match="already bound"):
        store.bind_task_remediation_retry(remediation_id, retry_event_id)
    store.close()


def test_version_eight_migrates_legacy_rows_without_erasing_history(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    store = _store(path)
    old = store.add_task_remediation(TASK, "REVIEW", "a" * 40)
    store.close()

    conn = sqlite3.connect(path)
    conn.executescript(
        """
        ALTER TABLE task_remediations RENAME TO task_remediations_v8;
        CREATE TABLE task_remediations (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(id),
            stage TEXT NOT NULL,
            candidate_sha TEXT NOT NULL,
            cleared INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        );
        INSERT INTO task_remediations(id, task_id, stage, candidate_sha, cleared, created_at)
            SELECT id, task_id, stage, candidate_sha, cleared, created_at FROM task_remediations_v8;
        DROP TABLE task_remediations_v8;
        DELETE FROM schema_migrations WHERE version>=8;
        DELETE FROM migration_audit WHERE version>=8;
        """
    )
    conn.commit()
    conn.close()

    upgraded = Store(path)
    upgraded.migrate()
    columns = {row["name"] for row in upgraded.conn.execute("PRAGMA table_info(task_remediations)")}
    assert {"budget_epoch", "retry_event_id"} <= columns
    assert upgraded.schema_version() >= 8
    assert upgraded.task_remediation(old)["budget_epoch"] == 0
    assert upgraded.task_remediation_summary(TASK)["cumulative_attempts"] == 1
    upgraded.close()


def test_postgres_contract_declares_recovery_ledger_parity() -> None:
    contract = postgres_schema_contract()
    assert "task_remediations" in contract["tables"]
    assert set(contract["tables"]) == set(contract["declared_tables"])
    schema = str(contract["schema_sql"])
    assert "budget_epoch INTEGER NOT NULL DEFAULT 0" in schema
    assert "retry_event_id TEXT" in schema


@pytest.mark.parametrize("cut", ["before_queue", "after_queue", "retry_binding"])
def test_workflow_repair_publication_is_atomic_across_reopen(tmp_path, monkeypatch, cut):
    from stagemesh import provider_operations
    from stagemesh.coordinator import Coordinator
    from stagemesh.domain import EvidenceKind, EvidenceStatus, Stage
    from stagemesh.provider_operations import OperationInputs
    from stagemesh.remediation import RemediationPolicy

    path = tmp_path / "workflow.sqlite3"
    store = _store(path)
    sha = "a" * 40
    store.add_candidate(TASK, sha, "synthetic", True)
    store.advance_task(TASK, Stage.VALIDATE)
    store.upsert_finding("workflow-proof", TASK, sha, "error", "Exact-head proof missing")
    evidence = {"contract_hash": "b" * 64, "baseline_sha": "c" * 40,
                "findings": [{"code": "scoped_workflow_unverified", "path": ".github/workflows/ci.yml",
                              "message": "Exact-head proof missing"}]}
    store.add_evidence(TASK, sha, EvidenceKind.VALIDATION, EvidenceStatus.FAILED, evidence)
    inputs = OperationInputs(TASK, "org/repo", "c" * 40, "b" * 64, None,
                             "IMPLEMENT", sha, None, None, None)
    monkeypatch.setattr(provider_operations, "current_implementation_inputs", lambda *_: inputs)

    def coordinator(active):
        value = object.__new__(Coordinator)
        value.store, value.project = active, tmp_path
        value.remediation_policy = RemediationPolicy()
        value._diagnose = lambda *_: None
        return value

    value = coordinator(store)
    original_queue = value._queue_remediation
    def interrupted(*args, **kwargs):
        if cut == "after_queue":
            original_queue(*args, **kwargs)
        raise RuntimeError("publication cut")
    with monkeypatch.context() as fault:
        if cut == "retry_binding":
            fault.setattr(store, "bind_task_remediation_retry", interrupted)
        else:
            fault.setattr(value, "_queue_remediation", interrupted)
        with pytest.raises(RuntimeError, match="publication cut"):
            value._remediate_or_block(TASK, sha, Stage.VALIDATE)
    assert store.task_remediation_count(TASK, "VALIDATE") == 0
    assert store.get_task(TASK)["stage"] == Stage.VALIDATE
    store.close()
    store = Store(path)
    store.migrate()
    value = coordinator(store)
    assert value._remediate_or_block(TASK, sha, Stage.VALIDATE) == 1
    assert value._remediate_or_block(TASK, sha, Stage.VALIDATE) == 1
    assert store.task_remediation_count(TASK, "VALIDATE") == 1
    assert store.conn.execute("SELECT COUNT(*) FROM retry_attempts").fetchone()[0] == 1
    assert store.latest_task_remediation(TASK)["retry_event_id"]
    assert store.latest_candidate(TASK)["sha"] == sha
    store.close()


@pytest.fixture
def workflow_ledger(tmp_path, monkeypatch):
    from stagemesh import provider_operations
    from stagemesh.provider_operations import OperationInputs
    from stagemesh.remediation import reserve_workflow_repair, workflow_proof_finding

    store = _store(tmp_path / "proof.sqlite3")
    candidate = "a" * 40
    store.add_candidate(TASK, candidate, "synthetic", True)
    current = [OperationInputs(TASK, "org/repo", "c" * 40, "b" * 64, None,
                              "IMPLEMENT", candidate, None, None, None)]
    monkeypatch.setattr(provider_operations, "current_implementation_inputs", lambda *_: current[0])
    payload = {"contract_hash": "b" * 64, "baseline_sha": "c" * 40,
               "findings": [{"code": "scoped_workflow_unverified", "path": ".github/workflows/ci.yml",
                             "message": "Exact-head proof missing"}]}
    def publish(identity):
        assert store.conn.in_transaction
        event = store.add_audit_event("task.remediation_queued", {"task_id": TASK, "remediation_id": identity})
        store.bind_task_remediation_retry(identity, event)
    def reserve():
        return reserve_workflow_repair(store, tmp_path, TASK, current[0].candidate_sha,
                                       payload, workflow_proof_finding(payload), 3, publish)
    yield store, current, payload, reserve
    store.close()


@pytest.mark.parametrize("change", ["new_candidate", "completed", "cleared", "superseded"])
def test_workflow_repair_allowance_cannot_be_reset(workflow_ledger, change):
    from dataclasses import replace
    from stagemesh.provider_operations import OperationRefusal

    store, current, _payload, reserve = workflow_ledger
    reserve()
    if change == "new_candidate":
        current[0] = replace(current[0], candidate_sha="e" * 40)
        store.add_candidate(TASK, "e" * 40, "synthetic", True)
    elif change == "cleared":
        store.clear_task_remediations(TASK, "VALIDATE")
    else:
        store.conn.execute("UPDATE retry_attempts SET state=?", ("SUCCEEDED" if change == "completed" else "SUPERSEDED",))
        store.conn.commit()
    with pytest.raises(OperationRefusal, match="workflow_repair_exhausted"):
        reserve()
    assert store.conn.execute("SELECT COUNT(*) FROM task_remediations").fetchone()[0] == 1
    assert store.conn.execute("SELECT COUNT(*) FROM retry_attempts").fetchone()[0] == 1


def test_workflow_repair_unknown_process_preserves_candidate_and_allowance(workflow_ledger):
    from stagemesh.provider_operations import OperationRefusal, reserve_attempt
    from stagemesh.review_identity import command_snapshot

    store, current, _payload, reserve = workflow_ledger
    intent = reserve_attempt(store, current[0], claim_id=None,
                             command=command_snapshot("synthetic", ["synthetic", "--test"]))
    with pytest.raises(OperationRefusal, match="operation_unknown"):
        reserve()
    assert store.task_remediation_count(TASK, "VALIDATE") == 0
    assert store.latest_candidate(TASK)["sha"] == current[0].candidate_sha
    assert store.conn.execute("SELECT status FROM executions WHERE id=?", (intent.execution_id,)).fetchone()[0] == "RUNNING"


@pytest.mark.parametrize("field", ["baseline_sha", "contract_hash"])
def test_workflow_repair_refuses_stale_proof_before_reserving(workflow_ledger, field):
    from stagemesh.provider_operations import OperationRefusal

    store, _current, payload, reserve = workflow_ledger
    payload[field] = "e" * (40 if field == "baseline_sha" else 64)
    with pytest.raises(OperationRefusal, match="workflow_repair_authority_changed"):
        reserve()
    assert store.task_remediation_count(TASK, "VALIDATE") == 0


def test_workflow_repair_rejects_corrupt_or_missing_publication(workflow_ledger):
    from stagemesh.provider_operations import OperationRefusal

    store, _current, _payload, reserve = workflow_ledger
    reserve()
    store.conn.execute("DELETE FROM retry_attempts")
    store.conn.commit()
    with pytest.raises(OperationRefusal, match="workflow_repair_publication_unproven"):
        reserve()
    assert store.task_remediation_count(TASK, "VALIDATE") == 1


def test_workflow_proof_never_infers_authority_from_prose():
    from stagemesh.provider_operations import OperationRefusal
    from stagemesh.remediation import workflow_proof_finding

    assert workflow_proof_finding({"findings": [{"message": "Workflow needs repair"}]}) is None
    bad = {"code": "scoped_workflow_unverified", "message": "repair", "path": "../ci.yml"}
    with pytest.raises(OperationRefusal, match="workflow_repair_finding_invalid"):
        workflow_proof_finding({"findings": [bad]})
    with pytest.raises(OperationRefusal, match="workflow_repair_finding_ambiguous"):
        workflow_proof_finding({"findings": [bad, bad]})



def test_workflow_repair_wording_drift_does_not_reset_allowance(workflow_ledger):
    from dataclasses import replace
    from stagemesh.provider_operations import OperationRefusal

    store, current, payload, reserve = workflow_ledger
    reserve()
    payload["findings"][0]["message"] = "The same proof is missing; latest run URL changed."
    reserve()
    assert store.task_remediation_count(TASK, "VALIDATE") == 1
    current[0] = replace(current[0], candidate_sha="e" * 40)
    store.add_candidate(TASK, "e" * 40, "synthetic", True)
    with pytest.raises(OperationRefusal, match="workflow_repair_exhausted"):
        reserve()


def test_workflow_repair_exhaustion_preserves_candidate_and_typed_owner(workflow_ledger, tmp_path):
    import json
    from dataclasses import replace
    from stagemesh.coordinator import Coordinator
    from stagemesh.domain import EvidenceKind, EvidenceStatus, Stage, TaskStatus
    from stagemesh.remediation import RemediationPolicy

    store, current, payload, reserve = workflow_ledger
    reserve()
    candidate = "e" * 40
    current[0] = replace(current[0], candidate_sha=candidate)
    store.add_candidate(TASK, candidate, "synthetic", True)
    store.advance_task(TASK, Stage.VALIDATE)
    store.upsert_finding("repeat-proof", TASK, candidate, "error", "Exact-head proof missing")
    store.add_evidence(TASK, candidate, EvidenceKind.VALIDATION, EvidenceStatus.FAILED, payload)
    value = object.__new__(Coordinator)
    value.store, value.project, value.remediation_policy = store, tmp_path, RemediationPolicy()
    assert value._remediate_or_block(TASK, candidate, Stage.VALIDATE) == 1
    assert store.get_task(TASK)["status"] == TaskStatus.BLOCKED
    assert store.latest_candidate(TASK)["sha"] == candidate
    assert store.task_remediation_count(TASK, "VALIDATE") == 1
    block = list(store.task_audit_events("task.block_classified", TASK))[-1]
    detail = json.loads(block["payload"])
    assert detail["failure_code"] == "workflow_repair_exhausted"
    assert detail["next_owner"] == "engineering"



@pytest.mark.parametrize("damage", ["duplicate", "identity_shape", "authority_extra", "finding_type", "wrong_role", "authority_candidate", "authority_authorization"])
def test_workflow_repair_receipt_corruption_fails_closed(workflow_ledger, damage):
    import json
    from stagemesh.provider_operations import OperationRefusal, _digest
    from stagemesh.remediation import WORKFLOW_REPAIR_EVENT

    store, _current, _payload, reserve = workflow_ledger
    reserve()
    row = list(store.task_audit_events(WORKFLOW_REPAIR_EVENT, TASK))[0]
    receipt = json.loads(row["payload"])
    if damage == "duplicate":
        store.add_audit_event(WORKFLOW_REPAIR_EVENT, receipt)
    else:
        if damage == "identity_shape":
            receipt["identity"] = []
        elif damage == "authority_extra":
            receipt["identity"]["authority"]["invented"] = True
        elif damage == "finding_type":
            receipt["finding"] = "untrusted prose"
        elif damage.startswith("authority_"):
            field = "candidate_sha" if damage == "authority_candidate" else "authorization_digest"
            receipt["identity"]["authority"][field] = "e" * 64
        else:
            receipt["identity"]["authority"]["role"] = "REVIEW_NORMAL"
        receipt["key"] = _digest(receipt["identity"])
        receipt["digest"] = _digest({k: v for k, v in receipt.items() if k != "digest"})
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(receipt), row["id"]))
        store.conn.commit()
    with pytest.raises(OperationRefusal, match="workflow_repair_receipt_(invalid|duplicate)"):
        reserve()
    assert store.task_remediation_count(TASK, "VALIDATE") == 1
    assert store.conn.execute("SELECT COUNT(*) FROM retry_attempts").fetchone()[0] == 1



def test_candidate_workflow_proof_drives_one_repair_and_exhaustion(tmp_path):
    import json
    from test_run_ready import _register_workload_task
    from test_workload_preflight import _full_fixture
    from stagemesh.contract_binding import bind_task_contract
    from stagemesh.coordinator import Coordinator
    from stagemesh.domain import EvidenceStatus, Stage, TaskStatus
    from stagemesh.git import GitWorkspace
    from stagemesh.remediation import WORKFLOW_REPAIR_EVENT
    from stagemesh.validation import Validator
    from stagemesh.workload_preflight import (
        WorkloadPreflightError, candidate_workflow_findings,
        freeze_workload_selection, preflight_workload, workload_identity,
    )

    fixture = _full_fixture(tmp_path)
    snapshot = dict(fixture.snapshot)
    snapshot["changes"] = [fixture.snapshot["changes"][3]]
    snapshot["children"] = []
    snapshot["expected"] = dict.fromkeys(fixture.snapshot["expected"], 0) | {
        "active_changes": 1, "direct": 1, "scenarios": 5, "task_types": 1,
    }
    fixture.write(snapshot)
    store, project, task = fixture.store, fixture.project, "task-3"
    _register_workload_task(store, task, "1003")
    (project / ".stagemesh/config.json").write_text(json.dumps({"github": {"owner": "org", "repo": "fixture"}}))
    report = preflight_workload(project, store)
    assert report["ok"] is True
    freeze_workload_selection(project, store, task, workload_identity(report, task))
    store.set_task_baseline(task, fixture.base)
    bind_task_contract(store, project, task, fixture.base)
    git = GitWorkspace(project)
    workflow = ".github/workflows/quality.yml"
    original = (project / workflow).read_text()

    def candidate(body, title):
        (project / workflow).write_text(body)
        git.run("add", "--", workflow)
        tree = git.run("write-tree").stdout.strip()
        sha = git.run("commit-tree", tree, "-p", fixture.base, "-m", title).stdout.strip()
        git.run("restore", "--source", fixture.base, "--staged", "--worktree", "--", workflow)
        store.add_candidate(task, sha, "synthetic", True)
        store.advance_task(task, Stage.VALIDATE)
        return sha

    try:
        valid = candidate(original + "\n# valid route retained\n", "preserve declared route")
        (project / workflow).write_text(original.replace("Exact head", "Mutable worktree drift"))
        assert candidate_workflow_findings(project, store, task, fixture.base, valid) == []
        git.run("restore", "--source", fixture.base, "--worktree", "--", workflow)
        assert Validator().validate(store, task, valid, project) is EvidenceStatus.PASSED
        for disabling in (
            original.replace("- name: Exact head", "- name: Exact head\n        if: false"),
            original.replace("  quality:", "  quality:\n    if: false"),
            original.replace("- name: Exact head", "- name: Exact head\n        continue-on-error: ${{ true }}"),
        ):
            disabled = candidate(disabling, "disable declared route")
            assert candidate_workflow_findings(project, store, task, fixture.base, disabled)
        first = candidate(original.replace("Exact head", "Wrong step"), "missing declared workflow proof")
        result = Validator().validate(store, task, first, project)
        proof = json.loads(store.conn.execute("SELECT payload FROM evidence WHERE candidate_sha=? ORDER BY rowid DESC LIMIT 1", (first,)).fetchone()[0])
        assert result is EvidenceStatus.FAILED, proof
        assert all(gate["status"] == "PASSED" for gate in proof["gates"])
        finding = next(item for item in proof["findings"] if item["code"] == "scoped_workflow_unverified")
        assert finding["workflow_proof"]["job"] == "quality"
        assert finding["workflow_proof"]["step"] == "Exact head"
        assert finding["workflow_proof"]["candidate_sha"] == first
        from copy import deepcopy
        from stagemesh.provider_operations import OperationRefusal
        from stagemesh.remediation import reserve_workflow_repair, workflow_proof_finding

        for corruption in ("path", "candidate", "job", "selection", "missing"):
            altered = deepcopy(proof)
            bad = next(item for item in altered["findings"] if item["code"] == "scoped_workflow_unverified")
            if corruption == "path":
                bad["path"] = bad["workflow_proof"]["workflow"] = ".github/workflows/other.yml"
            elif corruption == "candidate":
                bad["workflow_proof"]["candidate_sha"] = valid
            elif corruption == "selection":
                bad["workflow_proof"]["selection"]["snapshot_digest"] = "f" * 64
            elif corruption == "missing":
                del bad["workflow_proof"]
            else:
                bad["workflow_proof"]["job"] = "unapproved"
            with pytest.raises(OperationRefusal, match="workflow_repair_proof_changed"):
                reserve_workflow_repair(store, project, task, first, altered,
                                       workflow_proof_finding(altered), 3,
                                       lambda _: pytest.fail("corrupt proof published a repair"))
            assert store.task_remediation_count(task, "VALIDATE") == 0
        coordinator = Coordinator(store, project)
        coordinator._remediate_or_block(task, first, Stage.VALIDATE)
        assert store.get_task(task)["stage"] == Stage.IMPLEMENT
        assert store.task_remediation_count(task, "VALIDATE") == 1
        assert len(list(store.task_audit_events(WORKFLOW_REPAIR_EVENT, task))) == 1
        receipt = json.loads(list(store.task_audit_events(WORKFLOW_REPAIR_EVENT, task))[0]["payload"])
        assert receipt["finding"]["workflow_proof"] == finding["workflow_proof"]
        from stagemesh.provider_operations import _digest
        from stagemesh.remediation import _validate_workflow_repair_receipt

        for corruption in ("candidate_sha", "selection", "missing"):
            damaged = deepcopy(receipt)
            route = damaged["finding"]["workflow_proof"]
            if corruption == "candidate_sha":
                route["candidate_sha"] = valid
            elif corruption == "selection":
                route["selection"]["snapshot_digest"] = "f" * 64
            else:
                del damaged["finding"]["workflow_proof"]
            damaged["digest"] = _digest({k: v for k, v in damaged.items() if k != "digest"})
            with pytest.raises(OperationRefusal, match="workflow_repair_receipt_invalid"):
                _validate_workflow_repair_receipt(damaged, task)
        coordinator._remediate_or_block(task, first, Stage.VALIDATE)
        assert store.task_remediation_count(task, "VALIDATE") == 1
        second = candidate(original.replace("Exact head", "Still wrong step"), "same proof still missing")
        assert Validator().validate(store, task, second, project) is EvidenceStatus.FAILED
        coordinator._remediate_or_block(task, second, Stage.VALIDATE)
        assert store.get_task(task)["status"] == TaskStatus.BLOCKED
        assert store.task_remediation_count(task, "VALIDATE") == 1
        assert store.latest_candidate(task)["sha"] == second
        snapshot["changes"][0]["capability"]["step"] = "Changed authority"
        fixture.write(snapshot)
        with pytest.raises(WorkloadPreflightError, match="selected workload is missing or no longer valid"):
            candidate_workflow_findings(project, store, task, fixture.base, second)
    finally:
        store.close()
