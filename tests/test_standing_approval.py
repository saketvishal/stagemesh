from __future__ import annotations

import json

import pytest
from test_accountable_planning_approval import (
    AUTHORITY_PAYLOAD,
    BASELINE,
    CONTRACT,
    Project,
    _authority,
    _challenge,
    _spec,
    _write_config,
)

from stagemesh.spec_planning import (
    BOUNDARY_PICKUP,
    PROVIDER_PROCESS_ENV,
    PlanningApprovalRefusal,
    check_accountable_approval,
    freeze_planning_spec,
)
from stagemesh.standing_approval import (
    STANDING_APPLIED_EVENT,
    STANDING_NOT_APPLIED_EVENT,
    apply_standing_approval,
    record_standing_approval,
    standing_reuse_problem,
)


def _gate(root, *, challenge: bool = False, authority: dict | None = None) -> None:
    gate = {"require_approved_spec": True, "approval_authority": authority or AUTHORITY_PAYLOAD}
    if challenge:
        gate["require_plan_challenge"] = True
    _write_config(root, gate)


def _scope(project, allowed: list[str]) -> None:
    with project.store.conn:
        project.store.conn.execute(
            "UPDATE task_contracts SET canonical_json=? WHERE task_id=?",
            (json.dumps({"allowed_files": allowed, "forbidden_files": ["src/secret.py"]}), project.task_id),
        )


@pytest.fixture
def standing(tmp_path):
    project = Project(tmp_path)
    _gate(project.root)
    _scope(project, ["src/**"])
    record_standing_approval(project.store, project.task_id, authority=_authority())
    yield project
    project.store.close()


def _events(project, name: str) -> list[dict]:
    return [json.loads(row["payload"]) for row in project.store.task_audit_events(name, project.task_id)]


def test_pickup_is_refused_without_a_standing_approval_and_allowed_with_one(tmp_path) -> None:
    project = Project(tmp_path)
    try:
        _gate(project.root)
        before = check_accountable_approval(project.store, project.root, project.task_id, BOUNDARY_PICKUP, record_refusal=False)
        assert before is not None and not before.allowed
        assert apply_standing_approval(project.store, project.root, project.task_id) is None
        record_standing_approval(project.store, project.task_id, authority=_authority())
        report = apply_standing_approval(project.store, project.root, project.task_id)
        assert report is not None and report["approver_id"] == _authority().approver_id
        after = check_accountable_approval(project.store, project.root, project.task_id, BOUNDARY_PICKUP, record_refusal=False)
        # The synthetic project has no planner execution receipt, so role separation is the only remaining check:
        # the approval itself bound and was accepted.
        assert after is not None and after.reason == "approval_execution_identity_missing"
        applied = _events(project, STANDING_APPLIED_EVENT)
        assert applied[0]["approval_receipt_id"] == report["receipt_id"]
    finally:
        project.store.close()


def test_a_regenerated_plan_inside_the_file_scope_reuses_the_approval(standing) -> None:
    first = apply_standing_approval(standing.store, standing.root, standing.task_id)
    standing.write_spec({**_spec(), "behavior": ["a different but in-scope plan"], "affected_paths": ["src/y.py"]})
    second = apply_standing_approval(standing.store, standing.root, standing.task_id)
    assert first is not None and second is not None
    assert first["planning_spec_hash"] != second["planning_spec_hash"]
    assert len(standing.store.planning_approval_receipts(standing.task_id)) == 2


def test_a_plan_outside_the_approved_file_scope_needs_a_new_decision(standing) -> None:
    standing.write_spec({**_spec(), "affected_paths": ["src/x.py", "docs/other.md"]})
    problem, _ = standing_reuse_problem(standing.store, standing.root, standing.task_id)
    assert problem is not None and problem.startswith("plan_exceeds_approved_file_scope") and "docs/other.md" in problem
    assert apply_standing_approval(standing.store, standing.root, standing.task_id) is None
    assert standing.store.planning_approval_receipts(standing.task_id) == []
    assert _events(standing, STANDING_NOT_APPLIED_EVENT)[0]["reason"].startswith("plan_exceeds_approved_file_scope")


def test_a_path_the_contract_forbids_is_never_covered(standing) -> None:
    standing.write_spec({**_spec(), "affected_paths": ["src/secret.py"]})
    assert apply_standing_approval(standing.store, standing.root, standing.task_id) is None


def test_a_changed_contract_invalidates_the_standing_approval(standing) -> None:
    with standing.store.conn:
        standing.store.conn.execute("UPDATE task_contracts SET digest=? WHERE task_id=?", ("d" * 64, standing.task_id))
    standing.write_spec({**_spec(), "contract_hash": "d" * 64})
    problem, _ = standing_reuse_problem(standing.store, standing.root, standing.task_id)
    assert problem == "contract_changed_since_standing_approval"
    assert apply_standing_approval(standing.store, standing.root, standing.task_id) is None


def test_a_changed_authority_invalidates_the_standing_approval(standing) -> None:
    _gate(standing.root, authority={**AUTHORITY_PAYLOAD, "approver_id": "owner:someone-else"})
    problem, _ = standing_reuse_problem(standing.store, standing.root, standing.task_id)
    assert problem == "approval_authority_changed"


def test_a_plan_on_a_moved_baseline_is_not_reused_until_it_is_rebound(standing) -> None:
    standing.write_spec({**_spec(), "baseline_sha": "a" * 40})
    problem, _ = standing_reuse_problem(standing.store, standing.root, standing.task_id)
    assert problem == "plan_not_bound_to_current_contract_and_baseline"


@pytest.mark.parametrize("verdict", ["revise", "needs-human-decision"])
def test_a_challenge_that_raises_a_decision_needs_the_owner(tmp_path, verdict) -> None:
    project = Project(tmp_path, challenge=True)
    try:
        _gate(project.root, challenge=True)
        record_standing_approval(project.store, project.task_id, authority=_authority())
        path = project.root / ".stagemesh" / "planning" / f"{project.task_id}.challenge.json"
        payload = _challenge(freeze_planning_spec(_spec()).digest, "revise")
        if verdict == "needs-human-decision":
            payload = {**payload, "verdict": verdict, "required_decisions": ["pick a storage engine"], "findings": []}
        path.write_text(json.dumps(payload), encoding="utf-8")
        problem, _ = standing_reuse_problem(project.store, project.root, project.task_id)
        assert problem == "challenge_requires_owner_decision"
        assert apply_standing_approval(project.store, project.root, project.task_id) is None
    finally:
        project.store.close()


def test_an_accepted_challenge_with_no_decisions_is_covered(tmp_path) -> None:
    project = Project(tmp_path, challenge=True)
    try:
        _gate(project.root, challenge=True)
        record_standing_approval(project.store, project.task_id, authority=_authority())
        assert apply_standing_approval(project.store, project.root, project.task_id) is not None
    finally:
        project.store.close()


def test_a_provider_process_can_neither_record_nor_apply(standing, monkeypatch) -> None:
    monkeypatch.setenv(PROVIDER_PROCESS_ENV, "1")
    assert apply_standing_approval(standing.store, standing.root, standing.task_id) is None
    with pytest.raises(PlanningApprovalRefusal):
        record_standing_approval(standing.store, standing.task_id, authority=_authority())


def test_recording_the_same_standing_approval_twice_is_idempotent(standing) -> None:
    again = record_standing_approval(standing.store, standing.task_id, authority=_authority())
    assert again["receipt_recorded"] is False
    assert CONTRACT and BASELINE
