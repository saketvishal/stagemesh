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


def _execute_composed_planning(project, task, store, reopen, monkeypatch):
    """Interrupt only artifact writes; the CLI executes and verifies both providers."""
    from test_run_ready import _run
    from stagemesh import planning_execution
    from stagemesh.spec_planning import load_planning_challenge, planning_artifact_paths, planning_challenge_path

    original = planning_execution._write_new
    paths = (planning_artifact_paths(project, task)[0], planning_challenge_path(project, task))
    for number, (role, target) in enumerate(zip(("planner", "challenger"), paths, strict=True), 1):
        fired = []

        def cut(path, text, *, cut_target=target, cut_fired=fired):
            if path == cut_target:
                cut_fired.append(path)
                raise OSError("composed artifact publication cut")
            return original(path, text)

        result = None
        store.close()
        with monkeypatch.context() as interruption:
            interruption.setattr(planning_execution, "_write_new", cut)
            try:
                result = _run(project)
            except OSError as exc:
                assert str(exc) == "composed artifact publication cut"
        store = reopen(role + "_result")
        assert fired == [target], {"role": role, "fired": fired, "result": result}
        assert not target.exists(), result
        assert len(list(store.task_audit_events("provider.planning_result", task))) == number, result
    store.close()
    _, result = _run(project)
    store = reopen("planning_publication")
    assert result["detail"]["next_action"] == "obtain_planning_approval", result
    receipts = planning_execution.planning_execution_receipts(store, task)
    assert receipts["planner"]["execution_verified"] is True
    assert receipts["challenger"]["execution_verified"] is True
    assert receipts["challenger"]["review_protocol_version"] == 3
    assert load_planning_challenge(project, task)["version"] == 2
    assert receipts["planner"]["command_digest"] != receipts["challenger"]["command_digest"]
    store.close()
    _, replay = _run(project)
    store = reopen("planning_replay")
    assert replay["detail"]["next_action"] == "obtain_planning_approval", replay
    assert len(list(store.task_audit_events("provider.planning_result", task))) == 2
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
    assert len(list(store.task_audit_events("planning.spec_produced", task))) == 1
    assert len(list(store.task_audit_events("planning.challenge_produced", task))) == 1


def _execute_composed_implementation(project, task, store, inputs, adapter, command, monkeypatch, *, checkpoint=False):
    import json

    from stagemesh import provider_operations, providers
    from stagemesh.domain import ExecutionStatus
    from stagemesh.provider_events import ImplementationProgress
    from stagemesh.validation_slot import set_window_deadline
    import time

    launch = providers._launch_provider_process
    observed = []

    def inspect_and_launch(*args, **kwargs):
        assert not store.conn.in_transaction
        observer = Store(store.db_path)
        try:
            intents = [json.loads(row["payload"]) for row in observer.task_audit_events(provider_operations.EVENT, task)]
            intent = next(row for row in reversed(intents) if row["event"] == "intent" and row["inputs"]["role"] == "IMPLEMENT")
            qualification, = [item for row in observer.task_audit_events("provider.dispatch_qualification", task)
                              if (item := json.loads(row["payload"]))["intent_digest"] == intent["digest"]]
            assert qualification["intent_digest"] == intent["digest"]
            assert qualification["execution_id"] == intent["execution_id"]
            assert intent["command"] == command
            with pytest.raises(provider_operations.OperationRefusal, match="operation_(unknown|exhausted)"):
                provider_operations.reserve_attempt(observer, inputs, claim_id=claim, command=command)
            observed.append(provider_operations.DispatchIntent(
                intent["operation_digest"], intent["digest"], intent["execution_id"], intent["attempt"],
            ))
        finally:
            observer.close()
        return launch(*args, **kwargs)

    class SyntheticProgress(ImplementationProgress):
        def __init__(self, command):
            super().__init__(["codex"])

        def command(self, command):
            return command  # The disposable fixture already uses the test protocol.

    claim = store.acquire_claim(task, "fixture-continuation") if checkpoint else None
    with monkeypatch.context() as boundary:
        boundary.setattr(providers, "_launch_provider_process", inspect_and_launch)
        if checkpoint:
            boundary.setattr(providers, "ImplementationProgress", SyntheticProgress)
            set_window_deadline(time.time() + 90, draft_only=True)
        try:
            result = adapter.run(store, task, claim, project)
        finally:
            if checkpoint:
                set_window_deadline(None)
                store.release_claim(claim)
    assert result.status is ExecutionStatus.SUCCEEDED, result
    assert result.durable_handoff and result.candidate_sha is not None
    operation, = observed
    return operation, result.candidate_sha


def _execute_composed_reviews(project, task, store, candidate, adapters, reopen, monkeypatch):
    import json

    from stagemesh import provider_operations, providers
    from stagemesh.config import load_config
    from stagemesh.domain import EvidenceStatus
    from stagemesh.provider_pool import REVIEW, ProviderLog, ProviderPool
    from stagemesh.review import Reviewer

    pool = ProviderPool(adapters, {REVIEW: tuple(adapter.name for adapter in adapters)}, log=ProviderLog(echo=False))
    reviewer = Reviewer(review_pool=pool, require_independent=True, separate_roles=True,
                        adverse_policy=load_config(project).adverse_review)
    launch = providers._launch_provider_process

    def read_events(observer, event=provider_operations.EVENT):
        return [json.loads(row["payload"]) for row in observer.task_audit_events(event, task)]

    boundaries = []

    def inspect_and_launch(*args, **kwargs):
        assert not store.conn.in_transaction
        observer = Store(store.db_path)
        try:
            events = read_events(observer)
            intent = next(row for row in reversed(events) if row["event"] == "intent")
            assert intent["inputs"]["role"] in {"REVIEW_NORMAL", "REVIEW_ADVERSE"}
            assert intent["inputs"]["candidate_sha"] == candidate
            assert not any(row.get("intent_digest") == intent["digest"] for row in events)
            qualification, = [row for row in read_events(observer, "provider.dispatch_qualification")
                              if row["intent_digest"] == intent["digest"]]
            assert qualification["execution_id"] == intent["execution_id"]
            assert qualification["implementation_identity"]["provider"] == "fixture-builder"
            assert Path(args[0][0]).resolve() == Path(qualification["launch_executable"]).resolve()
            boundaries.append(intent)
        finally:
            observer.close()
        return launch(*args, **kwargs)

    with monkeypatch.context() as boundary:
        boundary.setattr(providers, "_launch_provider_process", inspect_and_launch)
        for role, adapter in zip(("normal", "adverse"), adapters, strict=True):
            status = reviewer.review(store, task, candidate, project, preferred_providers=(adapter.name,))
            evidence = store.conn.execute("SELECT candidate_sha,payload FROM evidence WHERE kind='REVIEW' ORDER BY rowid DESC LIMIT 1").fetchone()
            payload = json.loads(evidence["payload"]) if evidence is not None else {}
            assert status is EvidenceStatus.PASSED, (payload.get("review_infrastructure_failure"), payload.get("review_response"))
            intent = boundaries[-1]
            assert intent["inputs"]["role"] == "REVIEW_" + role.upper()
            assert intent["command"]["provider"] == adapter.name
            store = reopen(role + "_terminal")
            process, terminal = [row for row in read_events(store) if row.get("intent_digest") == intent["digest"]]
            assert process["event"] == "process" and process["pid"] > 0
            assert (terminal["event"], terminal["status"], terminal["candidate_sha"]) == ("terminal", "SUCCEEDED", candidate)
            retained = store.conn.execute("SELECT payload FROM evidence WHERE kind='REVIEW' ORDER BY rowid DESC LIMIT 1").fetchone()
            assert json.loads(retained["payload"]) == payload
            assert evidence["candidate_sha"] == candidate
            assert payload["review_role"] == role and payload["review_roles"][role]["executed"] is True
            assert payload["review_roles"][role]["provider"] == adapter.name
            inputs = provider_operations.current_review_inputs(store, project, task, candidate, "REVIEW_" + role.upper())
            with pytest.raises(provider_operations.OperationRefusal, match="operation_completed"):
                provider_operations.reserve_attempt(store, inputs, claim_id=None, command=intent["command"])

    assert len(boundaries) == 2
    assert len({row["operation_digest"] for row in boundaries}) == 2


def _exercise_composed_publication(project, git, baseline, task, candidate, policy, transport, reopen, monkeypatch, *, draft=False, checkpoint=False):
    import json
    import subprocess

    from stagemesh.autonomy.github_adapter import required_check_runs_ready
    from stagemesh.delivery_followup import register_pending_follow_ups
    from stagemesh.delivery_state import PR_CREATION_INTENT, PR_MERGED_OBSERVED, record_publication, task_delivery
    from stagemesh.github import GitHubClient
    from stagemesh.survivor_wave import TaskRecord, git_gh_pr_opener
    from stagemesh.task_sources import GitHubOutboundSync

    url = "https://github.com/o/r/pull/236"
    remote = "https://github.com/o/r.git"
    branch = f"wave/task-{task}"
    git.run("remote", "add", "origin", remote)
    git.run("update-ref", "refs/remotes/origin/main", baseline)
    hosted_prs = []
    writes = []
    real_run = subprocess.run

    def host_edge(argv, **kwargs):
        args = tuple(argv)
        if args[:2] == ("git", "push"):
            assert args[2:] == (remote, f"{candidate}:refs/heads/{branch}")
            writes.append("push")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if args[:3] in {("gh", "pr", "list"), ("gh", "pr", "create")}:
            assert args[3:5] == ("--repo", "github.com/o/r")
            assert args[args.index("--head") + 1] == branch
            if draft:
                assert kwargs["env"]["GH_TOKEN"] == "synthetic-hosting-token"
            if args[2] == "list":
                assert ("isDraft" in args[args.index("--json") + 1]) is draft
                return subprocess.CompletedProcess(argv, 0, json.dumps(hosted_prs), "")
            assert ("--draft" in args) is draft
            assert args[args.index("--base") + 1] == "main"
            assert not hosted_prs
            writes.append("create")
            hosted_prs.append({
                "url": url, "state": "OPEN", "headRefOid": candidate, "baseRefName": "main",
                "headRefName": branch, "isCrossRepository": False, "isDraft": draft,
            })
            return subprocess.CompletedProcess(argv, 0, url, "")
        assert args[0] != "gh" and args[:2] not in {
            ("git", "fetch"), ("git", "pull"), ("git", "clone"), ("git", "ls-remote"),
        }
        return real_run(argv, **kwargs)

    def open_exact_pr():
        with monkeypatch.context() as hosted:
            hosted.setattr(subprocess, "run", host_edge)
            if draft:
                hosted.setenv("STAGEMESH_GITHUB_TOKEN", "synthetic-hosting-token")
            return git_gh_pr_opener(project, base="main", draft=draft)(TaskRecord(task, integrated_candidate=candidate))

    if checkpoint:
        with monkeypatch.context() as hosted:
            hosted.setattr(subprocess, "run", host_edge)
            with pytest.raises(RuntimeError, match="checkpoint_delivery_requires_draft"):
                git_gh_pr_opener(project, base="main")(TaskRecord(task, integrated_candidate=candidate))
        assert not writes
    assert open_exact_pr() == url
    store = reopen("hosted_creation_before_receipt")
    assert not list(store.task_audit_events("delivery.pr_published", task))
    if draft:
        hosted_prs[0]["isDraft"] = False
        with pytest.raises(RuntimeError, match="not a hosted draft"):
            open_exact_pr()
        hosted_prs[0]["isDraft"] = True
    assert open_exact_pr() == url
    record_publication(store, task, url, candidate, "main", delivery_policy=policy)

    transport.merged = False
    transport.checks = "missing"
    for cut in (None, "published_ci_pending"):
        if cut is not None:
            store = reopen(cut)
        client = GitHubClient("o", "r", transport)
        runs = client.check_runs(candidate)
        assert runs.status == "OK"
        assert not required_check_runs_ready(runs.payload, candidate, policy["required_checks"], policy["check_app_id"])
        assert not GitHubOutboundSync(store, client).reconcile_merged(task)
        delivery = task_delivery(store, task, "o/r")
        assert not delivery.complete and (delivery.pr_url, delivery.head_sha) == (url, candidate)
        (follow_up,) = register_pending_follow_ups(
            store, project, [task], repository="o/r", open_prs=True, merge_authorized=False,
            merge_policy=None, required_checks=policy["required_checks"], authorized_by="synthetic --pr-only",
            window_id="composed-publication", base_argv=("run-window", "--pr-only"), base="main", scheduler=None,
        )
        assert follow_up["state"] == "not_followed" and "did not authorize merge" in follow_up["reason"]
        assert not list(store.task_audit_events(PR_MERGED_OBSERVED, task))
    assert open_exact_pr() == url and writes == ["push", "create"]
    intent, = store.task_audit_events(PR_CREATION_INTENT, task)
    assert json.loads(intent["payload"]).get("draft", False) is draft
    assert not transport.calls("PUT") and not transport.calls("PATCH")
    transport.merged = True  # Independent synthetic hosted merge for the existing reconciliation stage.
    transport.checks = "success"


def _synthetic_infrastructure_receipts(path, monkeypatch):
    import hashlib
    from stagemesh import provider_infrastructure_recovery as recovery

    path.mkdir()
    for name, text, setting in (
        ("audit-index-stdin-control.out.log", b"failed on affected source, passed on corrected source", "REGRESSION_RECEIPT"),
        ("review-audit-index.out.log", b"independently accepted correction fixture", "CORRECTION_REVIEW"),
    ):
        (path / name).write_bytes(text)
        monkeypatch.setattr(recovery, setting, hashlib.sha256(text).hexdigest())
    return path


def _authorize_composed_infrastructure_recovery(project, task, store, inputs, adapter, command, monkeypatch, *, checkpoint=False):
    import sys
    import time

    from stagemesh import provider_infrastructure_recovery as recovery, provider_operations
    from stagemesh.domain import ExecutionStatus, Stage
    from stagemesh.provider_acceptance import record_dispatch_qualification
    from stagemesh.workspaces import prepare_task_workspace

    store.advance_task(task, Stage.IMPLEMENT)
    worktree = prepare_task_workspace(project, task)
    for reason in ("implementation_failure", "provider_timeout"):
        attempt = provider_operations.reserve_attempt(store, inputs, claim_id=None, command=command)
        record_dispatch_qualification(store, attempt, adapter=adapter, capability="code", launch_cwd=worktree)
        if reason == "implementation_failure":
            provider_operations.bind_process(store, attempt, pid=4321, boot_id="synthetic",
                executable=sys.executable,
                process_create_time=(time.time() - 6 + recovery.WINDOWS_EPOCH_SECONDS) * 10_000_000)
            store.add_audit_event("task.implementation_unsuccessful", {
                "task_id": task, "execution_id": attempt.execution_id, "candidate_sha": None,
                "reason": reason, "provider_output": (
                    "Warning: no stdin data received in 3s. "
                    "Error: Input must be provided either through stdin or as a prompt argument."
                ),
            })
        provider_operations.finish_attempt(store, attempt, ExecutionStatus.FAILED, result=reason)
    with pytest.raises(provider_operations.OperationRefusal, match="operation_exhausted"):
        provider_operations.reserve_attempt(store, inputs, claim_id=None, command=command)
    monkeypatch.setattr(recovery, "_verified_runtime", lambda: "f" * 40)
    evidence = _synthetic_infrastructure_receipts(project.parent / "correction-evidence", monkeypatch)
    preview = recovery.authorize(store, project, task, evidence, None)
    recovery.authorize(store, project, task, evidence, preview["approval_digest"])
    if checkpoint:
        from stagemesh.autonomy.destructive_git import execute_preserved_cleanup
        from stagemesh.git import GitWorkspace

        claim = store.acquire_claim(task, "timeout-fixture")
        successor = provider_operations.reserve_attempt(store, inputs, claim_id=claim, command=command)
        record_dispatch_qualification(store, successor, adapter=adapter, capability="code", launch_cwd=worktree)
        provider_operations.bind_process(store, successor, pid=4322, boot_id="synthetic",
                                          executable=sys.executable, process_create_time=time.time())
        provider_operations.finish_attempt(store, successor, ExecutionStatus.FAILED, result="provider_timeout")
        target = worktree / "generated/ts.test.js"
        target.parent.mkdir(exist_ok=True)
        target.write_text("// partial fixture\n", encoding="utf-8")
        cleanup = execute_preserved_cleanup(store, project, task, worktree, inputs.baseline_sha,
            "discard a failed provider's partial edits only after preserving them")
        assert cleanup.completed and cleanup.preserved_ref
        sha = GitWorkspace(project).run("rev-parse", cleanup.preserved_ref).stdout.strip()
        store.release_claim(claim)
        monkeypatch.setattr(recovery, "_checkpoint_runtime", lambda: "e" * 40)
        args = (store, project, task, sha, 60, 20, "Finish the fixture in scope.")
        preview = recovery.authorize_checkpoint(*args, None)
        recovery.authorize_checkpoint(*args, preview["approval_digest"])


@pytest.mark.parametrize(
    ("executed_planning", "executed_implementation", "executed_review", "infrastructure_recovery"),
    [(False, False, False, False), (True, False, False, False), (False, True, False, False),
     (True, True, False, False), (False, True, True, False), (True, True, True, False),
     (False, True, True, True), (False, True, True, "checkpoint")],
    ids=["seeded-planning", "executed-planning", "executed-implementation", "executed-planning-and-implementation",
         "executed-implementation-and-review", "executed-full-lifecycle", "corrected-infrastructure-draft-only", "preserved-checkpoint-draft-only"],
)
def test_composed_objective_delivery_reopens_without_duplicate_effects(
    tmp_path, monkeypatch, executed_planning, executed_implementation, executed_review, infrastructure_recovery,
):
    """Exercise staged synthetic provider processes with simulated hosting effects."""
    import json
    import shlex
    import sys
    from test_accountable_planning_approval import Lifecycle, _gate_config
    from test_exact_delivery import ExactTransport
    from test_objective_governance import _challenge, _evaluation, _plan
    from test_provider_acceptance import _dispatch_receipt
    from test_run_ready import _register_workload_task
    from test_workload_preflight import _full_fixture

    from stagemesh import exact_delivery, objective_delivery, provider_operations
    from stagemesh.contract_binding import bind_task_contract
    from stagemesh.config import load_config
    from stagemesh.delivery_state import PR_MERGED_OBSERVED, record_publication, task_delivery
    from stagemesh.domain import EvidenceKind, EvidenceStatus, ExecutionStatus, Stage
    from stagemesh.git import GitWorkspace
    from stagemesh.github import GitHubClient
    from stagemesh.integration import Integrator
    from stagemesh.objective_attachment import attach_objective
    from stagemesh.objective_governance import save_objective_challenge, save_objective_evaluation, save_objective_plan
    from stagemesh.outbound_lifecycle import sync_outbound_outcomes
    from stagemesh.provider_acceptance import require_dispatch_readiness, record_dispatch_qualification
    from stagemesh.providers import RuntimeCommandAdapter
    from stagemesh.review_identity import command_snapshot, record_implementation_identity, require_independent_implementation_lineage
    from stagemesh.task_sources import GitHubOutboundSync
    from stagemesh.spec_planning import record_planning_approval
    from stagemesh.validation import Validator
    from stagemesh.workload_preflight import freeze_workload_selection, preflight_workload, workload_identity

    fixture = _full_fixture(tmp_path)
    store, project, task = fixture.store, fixture.project, "task-0"
    snapshot = dict(fixture.snapshot)
    snapshot["changes"] = [fixture.snapshot["changes"][0]]
    snapshot["children"] = []
    snapshot["expected"] = dict.fromkeys(fixture.snapshot["expected"], 0) | {
        "active_changes": 1, "direct": 1, "scenarios": 5, "task_types": 1,
    }
    fixture.write(snapshot)
    _register_workload_task(store, task, "1000")
    config = {"github": {"owner": "o", "repo": "r"},
              "planning_gate": _gate_config("github:owner"),
              "routing": {"require_independent_review": True},
              "merging": {"required_checks": ["check"], "check_app_id": 42}}
    if executed_planning:
        from test_planning_execution import PROVIDER, _script, _governed_config

        script = _script(tmp_path)
        approved_contract = json.loads((project / ".stagemesh/contracts/task-0.json").read_text())
        script.write_text(PROVIDER.replace('"affected_paths": ["README.md"]',
            '"affected_paths": ' + json.dumps(approved_contract["allowed_files"])), encoding="utf-8")
        governed = _governed_config(script)
        config = {**governed, **config,
            "planning_gate": {**governed["planning_gate"], **config["planning_gate"]},
            "merging": {"mode": "pr_only", **config["merging"]}}
    checkpoint = infrastructure_recovery == "checkpoint"
    implementation_command = (sys.executable, "-c", "pass # implement")
    if executed_implementation:
        script = tmp_path / "synthetic_implementation.py"
        script.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "assert 'generated/ts.test.js' in sys.stdin.read()\n"
            "target = Path('generated/ts.test.js')\n"
            "target.parent.mkdir(exist_ok=True)\n"
            + ("assert target.read_text(encoding='utf-8') == '// partial fixture\\n'\n" if checkpoint else "")
            + "target.write_text('// composed synthetic candidate\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        implementation_command = (sys.executable, str(script))
        config.setdefault("providers", {})["fixture-builder"] = {
            "command": shlex.join(implementation_command), "capabilities": ["code"],
        }
        if executed_planning:
            config["authorization"]["unattended_providers"].append("fixture-builder")
    review_adapters = []
    if executed_review:
        from test_provider_pool import _provider_executables

        script = tmp_path / "synthetic_review.py"
        script.write_text(
            "from pathlib import Path\n"
            "import subprocess\n"
            "import sys\n"
            "candidate = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
            "prompt = sys.stdin.read()\n"
            "assert f'Review candidate {candidate}' in prompt\n"
            "assert sys.argv[1] in prompt\n"
            "assert Path('generated/ts.test.js').read_text(encoding='utf-8') == '// composed synthetic candidate\\n'\n"
            "print('{\"decision\":\"PASS\"}')\n",
            encoding="utf-8",
        )
        names = ["fixture-normal", "fixture-adverse"]
        if executed_planning:
            config["authorization"]["unattended_providers"].extend(names)
        executables = _provider_executables(tmp_path / "review-runtime", names)
        for name, instruction in zip(names, ("Normal review:", "Blocking severities:"), strict=True):
            command = (executables[name], str(script), instruction)
            config["providers"][name] = {"command": shlex.join(command), "capabilities": ["review"]}
            review_adapters.append(RuntimeCommandAdapter(name, command, frozenset({"review"})))
    (project / ".stagemesh/config.json").write_text(json.dumps(config), encoding="utf-8")
    cuts = []

    def reopen(cut):
        nonlocal store
        database = store.db_path
        store.close()
        store = Store(database)
        store.migrate()
        cuts.append(cut)
        return store

    def count(table, where="1=1", args=()):
        return store.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]

    try:
        selection = workload_identity(preflight_workload(project, store), task)
        freeze_workload_selection(project, store, task, selection)
        reopen("selection")
        assert freeze_workload_selection(project, store, task, selection) == selection
        store.set_task_baseline(task, fixture.base)
        bind_task_contract(store, project, task, fixture.base)
        reopen("contract")
        contract = dict(store.task_contract(task))
        # Reuse the established synthetic accountable-planning fixture on this
        # real repository and task, rather than replacing any authority gate.
        if executed_planning:
            _execute_composed_planning(project, task, store, reopen, monkeypatch)
        else:
            lifecycle = Lifecycle.__new__(Lifecycle)
            lifecycle.root, lifecycle.store, lifecycle.task_id = project, store, task
            (project / ".stagemesh/planning").mkdir(exist_ok=True)
            lifecycle.write_plan({"behavior": ["Add a synthetic test"],
                                  "affected_paths": ["generated/ts.test.js"],
                                  "acceptance_checks": ["aggregate"],
                                  "contract_hash": contract["digest"], "baseline_sha": fixture.base})
            reopen("planning")
        record_planning_approval(store, project, task,
            authority=load_config(project).approval_authority, require_challenge=True)
        reopen("approval")
        objective = _plan()
        objective["tasks"] = [{"id": task, "title": "Synthetic terminal task", "dependencies": [],
                               "criterion_ids": ["feature", "restart"]}]
        plan, _ = save_objective_plan(store, project, objective)
        reopen("objective_plan")
        challenge, _ = save_objective_challenge(store, project, _challenge(plan), plan)
        reopen("objective_challenge")
        attachment = attach_objective(store, project, task, "OBJ-1")
        reopen("attachment")
        assert attach_objective(store, project, task, "OBJ-1") == attachment

        inputs = provider_operations.current_implementation_inputs(store, project, task)
        assert inputs is not None
        implementer = RuntimeCommandAdapter("fixture-builder", implementation_command)
        _dispatch_receipt(store, implementer)
        command = command_snapshot(implementer.name, implementer.command)
        git = GitWorkspace(project)
        if infrastructure_recovery:
            _authorize_composed_infrastructure_recovery(project, task, store, inputs, implementer, command, monkeypatch, checkpoint=checkpoint)
            reopen("infrastructure_recovery_approval")
        if executed_implementation:
            operation, candidate = _execute_composed_implementation(
                project, task, store, inputs, implementer, command, monkeypatch, checkpoint=checkpoint,
            )
            assert git.run("show", f"{candidate}:generated/ts.test.js").stdout == "// composed synthetic candidate\n"
            assert git.run("rev-parse", f"{candidate}^").stdout.strip() == fixture.base
            assert git.run("rev-parse", "HEAD").stdout.strip() == fixture.base
        else:
            require_dispatch_readiness(store, implementer.name, "code", adapter=implementer, launch_cwd=project)
            operation = provider_operations.reserve_attempt(store, inputs, claim_id=None, command=command)
            record_dispatch_qualification(store, operation, adapter=implementer, capability="code", launch_cwd=project)
            reopen("provider_intent")
            with pytest.raises(provider_operations.OperationRefusal, match="operation_unknown"):
                provider_operations.reserve_attempt(store, inputs, claim_id=None, command=command)
            target = project / "generated/ts.test.js"
            target.parent.mkdir(exist_ok=True)
            target.write_text("// composed synthetic candidate\n", encoding="utf-8")
            git.run("add", "--", "generated/ts.test.js")
            tree = git.run("write-tree").stdout.strip()
            candidate = git.run("commit-tree", tree, "-p", fixture.base, "-m", "synthetic lifecycle").stdout.strip()
            git.run("restore", "--source", fixture.base, "--staged", "--worktree", "--", "generated/ts.test.js")

            def publish_candidate():
                store.add_candidate(task, candidate, "fixture-builder", True)
                record_implementation_identity(store, task, candidate, operation.execution_id, command)

            provider_operations.finish_attempt(store, operation, ExecutionStatus.SUCCEEDED,
                candidate_sha=candidate, publish=publish_candidate)
        reopen("candidate_terminal")
        provider_operations.finish_attempt(store, operation, ExecutionStatus.SUCCEEDED,
            candidate_sha=candidate, publish=lambda: pytest.fail("candidate published twice"))
        with pytest.raises(provider_operations.OperationRefusal, match="operation_candidate_recorded"):
            provider_operations.reserve_attempt(store, inputs, claim_id=None, command=command)
        assert Validator().validate(store, task, candidate, project) is EvidenceStatus.PASSED
        reopen("validation")
        binding = dict(store.contract_binding(task, candidate))
        if executed_review:
            for adapter in review_adapters:
                _dispatch_receipt(store, adapter)
            _execute_composed_reviews(project, task, store, candidate, review_adapters, reopen, monkeypatch)
        else:
            roles = {}
            policy = load_config(project).adverse_review
            for role in ("normal", "adverse"):
                provider = "fixture-" + role
                # Review is simulated in this Store-only section. Give each fixture
                # qualification a separate on-disk executable identity.
                executable = tmp_path / (provider + ".exe")
                executable.write_text(provider, encoding="utf-8")
                executable.chmod(0o700)
                adapter = RuntimeCommandAdapter(provider, (str(executable),))
                _dispatch_receipt(store, adapter)
                identity = command_snapshot(provider, adapter.command)
                require_independent_implementation_lineage(store, task, candidate, identity)
                require_dispatch_readiness(store, provider, "review", adapter=adapter, launch_cwd=project)
                review_inputs = provider_operations.current_review_inputs(store, project, task, candidate, "REVIEW_" + role.upper())
                review = provider_operations.reserve_attempt(store, review_inputs, claim_id=None, command=identity)
                record_dispatch_qualification(store, review, adapter=adapter, capability="review", launch_cwd=project)
                reopen(role + "_intent")
                with pytest.raises(provider_operations.OperationRefusal, match="operation_unknown"):
                    provider_operations.reserve_attempt(store, review_inputs, claim_id=None, command=identity)
                roles[role] = {**identity, "role": role, "command": "sha256:" + identity["command_digest"],
                    "candidate_sha": candidate, "contract_hash": binding["digest"], "policy_digest": policy.digest(),
                    "verdict": "PASS", "findings": [], "execution_id": review.execution_id, "executed": True}
                payload = {"contract_version": binding["version"], "contract_hash": binding["digest"],
                    "baseline_sha": fixture.base, "candidate_sha": candidate, "independent_reviewer": True,
                    "review_execution_invoked": True, "implementer_provider": "fixture-builder",
                    "review_provider": provider, "findings": [], "review_role": role, "review_roles": dict(roles),
                    "adverse_policy_digest": policy.digest(), "adverse_review_gate": role == "adverse",
                    "implementer_command": "sha256:" + command["command_digest"],
                    "implementer_execution_id": operation.execution_id, "implementer_origin_candidate": candidate}
                provider_operations.finish_attempt(store, review, ExecutionStatus.SUCCEEDED, candidate_sha=candidate,
                    publish=lambda review_payload=payload: store.add_evidence(task, candidate, EvidenceKind.REVIEW, EvidenceStatus.PASSED, review_payload))
                reopen(role + "_terminal")
                provider_operations.finish_attempt(store, review, ExecutionStatus.SUCCEEDED, candidate_sha=candidate,
                    publish=lambda: pytest.fail("review evidence published twice"))
                with pytest.raises(provider_operations.OperationRefusal, match="operation_completed"):
                    provider_operations.reserve_attempt(store, review_inputs, claim_id=None, command=identity)
        assert Integrator(require_independent_review=True).integrate(store, task, candidate, project) is EvidenceStatus.UNKNOWN
        with pytest.raises(ValueError, match="objective_evaluation_missing"):
            record_publication(store, task, "https://github.com/o/r/pull/236", candidate, "main")
        assert count("audit_events", "event_type='delivery.pr_published'") == 0
        transport = ExactTransport(candidate)
        assert not GitHubOutboundSync(store, GitHubClient("o", "r", transport)).reconcile_merged(task)
        assert transport.requests == []
        evaluation = _evaluation(plan, accepted_challenge=challenge)
        evaluation["candidate_sha"] = candidate
        for criterion in evaluation["criteria"]:
            kind = "VALIDATION" if criterion["criterion_id"] == "feature" else "REVIEW"
            evidence = dict(store.conn.execute("SELECT * FROM evidence WHERE task_id=? AND kind=? ORDER BY rowid DESC LIMIT 1", (task, kind)).fetchone())
            criterion["evidence_refs"] = [objective_delivery.evidence_reference(evidence)]
        save_objective_evaluation(store, project, evaluation, plan, challenge)
        reopen("evaluation")
        assert Integrator(require_independent_review=True).integrate(store, task, candidate, project) is EvidenceStatus.PASSED
        reopen("integration")
        store.advance_task(task, Stage.DONE)
        reopen("done")
        policy = exact_delivery.prepare_publication(store, task, candidate, "main")
        reopen("publication_policy")
        assert exact_delivery.prepare_publication(store, task, candidate, "main") == policy
        if executed_review:
            _exercise_composed_publication(project, git, fixture.base, task, candidate, policy, transport, reopen, monkeypatch,
                                           draft=bool(infrastructure_recovery), checkpoint=checkpoint)
        else:
            record_publication(store, task, "https://github.com/o/r/pull/236", candidate, "main", delivery_policy=policy)
        reopen("publication")
        record_publication(store, task, "https://github.com/o/r/pull/236", candidate, "main", delivery_policy=policy)
        if infrastructure_recovery:
            assert operation.operation_digest != inputs.operation_digest and operation.attempt == 1
            assert count("executions", "kind='IMPLEMENTATION' AND status='FAILED'") == (3 if checkpoint else 2)
            assert count("executions", "kind='IMPLEMENTATION' AND status='SUCCEEDED'") == 1
            assert count("evidence", "kind='VALIDATION'") == 1
            assert count("evidence", "kind='REVIEW'") == 2
            assert count("candidates", "task_id=?", (task,)) == 1
            assert count("audit_events", "event_type='delivery.pr_published'") == 1
            assert task_delivery(store, task).state == "PUBLISHED"
            assert count("audit_events", "event_type=?", (PR_MERGED_OBSERVED,)) == 0
            assert not transport.calls("PUT") and not transport.calls("PATCH")
            return
        transport.app_id = 999
        assert not GitHubOutboundSync(store, GitHubClient("o", "r", transport)).reconcile_merged(task)
        assert count("audit_events", "event_type=?", (PR_MERGED_OBSERVED,)) == 0
        assert not transport.calls("PATCH")
        transport.app_id = 42
        for cut in ("merge_observation", "outbound_close", "repeated_reconciliation"):
            sync = GitHubOutboundSync(store, GitHubClient("o", "r", transport))
            if cut == "merge_observation":
                assert sync.reconcile_merged(task)
            else:
                sync_outbound_outcomes(store, sync, frozenset({"github"}), [store.get_task(task)], {})
            reopen(cut)
            assert task_delivery(store, task).state == "MERGED"
        assert count("executions", "kind='IMPLEMENTATION'") == 1
        # The runtime adds an owner execution for each actual review role.
        assert count("executions", "kind='REVIEW'") == 4 + 2 * int(executed_review)
        assert count("executions", "kind='VALIDATION'") == 1
        assert count("executions", "kind='INTEGRATION'") == 1
        assert count("audit_events", "event_type='provider.dispatch_qualification'") == 3
        assert count("audit_events", "event_type='provider.operation' AND json_extract(payload, '$.event')='intent'") == (5 if executed_planning else 3)
        assert count("audit_events", "event_type='provider.operation' AND json_extract(payload, '$.event')='terminal'") == (5 if executed_planning else 3)
        assert count("audit_events", "event_type='provider.operation' AND json_extract(payload, '$.event')='process'") == (
            2 * int(executed_planning) + int(executed_implementation) + 2 * int(executed_review)
        )
        assert count("audit_events", "event_type='candidate.implementation_identity'") == 1
        assert count("evidence", "kind='REVIEW'") == 2
        assert count("candidates", "task_id=?", (task,)) == 1
        assert count("audit_events", "event_type='delivery.pr_published'") == 1
        assert count("audit_events", "event_type=?", (PR_MERGED_OBSERVED,)) == 1
        assert count("tasks") == 1  # No recovery follow-up was manufactured.
        assert count("task_remediations") == 0
        assert len(transport.calls("PATCH")) == 1
        assert not transport.calls("PUT")  # External merge is observed, never repeated.
        posts = transport.calls("POST")
        assert len(posts) == 1 and posts[0][1].endswith("/issues/1000/comments")
        assert len(cuts) == 22 + 3 * int(executed_planning) - int(executed_implementation)
        assert len(set(cuts)) == len(cuts)
    finally:
        store.close()
