from __future__ import annotations

import copy
import json

import pytest

from stagemesh.spec_planning import (
    MAX_CANONICAL_CHARS,
    MAX_ITEMS,
    PlanningSpecError,
    fit_provider_planning_challenge,
    fit_provider_planning_spec,
    freeze_planning_challenge,
    freeze_planning_spec,
    validate_planning_challenge,
    validate_planning_spec,
)

CONTRACT_HASH = "a" * 64
BASELINE = "b" * 40


def _payload() -> dict:
    return {
        "behavior": ["Validate a planning spec"],
        "non_goals": ["No automatic approval"],
        "affected_paths": ["src/stagemesh/spec_planning.py", "tests/*.py"],
        "acceptance_checks": ["pytest tests/test_spec_planning.py"],
        "decisions": [{"question": "Where does it live?", "resolution": "spec_planning module"}],
        "spec_refs": ["docs/spec.md"],
        "contract_hash": CONTRACT_HASH,
        "baseline_sha": BASELINE,
    }


def _problems(payload) -> tuple[str, ...]:
    spec, problems = validate_planning_spec(payload)
    assert spec is None
    return problems


def test_valid_spec_freezes_stable_identity_bound_to_contract_and_baseline():
    frozen = freeze_planning_spec(_payload())
    again = freeze_planning_spec(copy.deepcopy(_payload()))
    assert frozen.digest == again.digest and frozen.canonical_json == again.canonical_json
    assert frozen.evidence_payload()["contract_hash"] == CONTRACT_HASH
    assert frozen.evidence_payload()["baseline_sha"] == BASELINE
    assert frozen.spec.spec_refs == ("docs/spec.md",)
    for field, value in (("contract_hash", "c" * 64), ("baseline_sha", "d" * 40), ("behavior", ["Other"])):
        changed = _payload()
        changed[field] = value
        assert freeze_planning_spec(changed).digest != frozen.digest


def test_empty_non_goals_and_missing_optional_fields_are_accepted():
    payload = _payload()
    payload["non_goals"] = []
    del payload["decisions"], payload["spec_refs"]
    assert freeze_planning_spec(payload).spec.decisions == ()


def test_missing_and_empty_required_fields_are_all_reported():
    payload = _payload()
    del payload["behavior"], payload["contract_hash"]
    payload["acceptance_checks"] = []
    problems = _problems(payload)
    assert "behavior is required" in problems
    assert "acceptance_checks must not be empty" in problems
    assert "contract_hash must be a lowercase hex digest" in problems


def test_unresolved_decision_is_rejected():
    payload = _payload()
    payload["decisions"].append({"question": "Which format?", "resolution": "  "})
    assert any(p.startswith("unresolved decision: Which format?") for p in _problems(payload))


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "C:/x", "../outside", "src/../../x", ".git/config", ".stagemesh/queue.json", "./.stagemesh/x"]
)
def test_invalid_or_reserved_affected_paths_are_rejected(path):
    payload = _payload()
    payload["affected_paths"] = [path]
    assert _problems(payload)


@pytest.mark.parametrize(
    "path",
    [
        "src/bad\x00.py",
        "src/bad\x01.py",
        "src/bad\x1f.py",
        'src/bad".py',
        "src/bad<.py",
        "src/bad>.py",
        "src/bad|.py",
        ".GIT/config",
        ".STAGEMESH/queue.json",
        "./.GiT/config",
        ".StAgEmEsH\\queue.json",
    ],
)
def test_invalid_affected_paths_cannot_be_frozen(path):
    payload = _payload()
    payload["affected_paths"] = [path]
    assert any("affected_paths" in problem for problem in _problems(payload))
    with pytest.raises(PlanningSpecError):
        freeze_planning_spec(payload)


def test_invalid_spec_refs_are_rejected():
    payload = _payload()
    payload["spec_refs"] = ["../secret.md"]
    assert any("spec_refs" in p for p in _problems(payload))


def test_size_limits_are_enforced():
    payload = _payload()
    payload["behavior"] = [f"item {i}" for i in range(MAX_ITEMS + 1)]
    assert any("behavior has" in p for p in _problems(payload))
    payload = _payload()
    payload["behavior"] = ["x" * 501]
    assert any("limit is 500" in p for p in _problems(payload))
    payload = _payload()
    payload["behavior"] = [f"{i:03d}" + "y" * 400 for i in range(MAX_ITEMS)]
    payload["non_goals"] = [f"{i:03d}" + "z" * 400 for i in range(MAX_ITEMS)]
    assert any(f"limit is {MAX_CANONICAL_CHARS}" in p for p in _problems(payload))


def test_provider_fitting_does_not_rewrite_already_valid_artifacts() -> None:
    spec = _payload()
    challenge = {
        "version": 1,
        "planning_spec_hash": "c" * 64,
        "planner_provider": "planner",
        "challenger_provider": "challenger",
        "verdict": "accept",
        "findings": [{"kind": "missing-test", "summary": "Add a boundary test"}],
        "required_decisions": [],
    }

    assert fit_provider_planning_spec(spec).canonical_json == freeze_planning_spec(spec).canonical_json
    assert (
        fit_provider_planning_challenge(challenge).canonical_json
        == freeze_planning_challenge(challenge).canonical_json
    )


def test_provider_fitting_refuses_to_truncate_protected_decisions() -> None:
    spec = _payload()
    spec["decisions"] = [
        {"question": f"question-{index}-" + "q" * 480, "resolution": "r" * 500}
        for index in range(MAX_ITEMS)
    ]
    challenge = {
        "version": 1,
        "planning_spec_hash": "c" * 64,
        "planner_provider": "planner",
        "challenger_provider": "challenger",
        "verdict": "needs-human-decision",
        "findings": [],
        "required_decisions": [f"decision-{index}-" + "d" * 480 for index in range(MAX_ITEMS)],
    }

    with pytest.raises(PlanningSpecError, match="cannot fit"):
        fit_provider_planning_spec(spec)
    with pytest.raises(PlanningSpecError, match="cannot fit"):
        fit_provider_planning_challenge(challenge)


def test_provider_fitting_preserves_distinct_items_with_shared_prefixes() -> None:
    payload = _payload()
    shared = "shared-prefix-" + "p" * 380
    payload["behavior"] = [shared + f"-behavior-{index:02d}" for index in range(MAX_ITEMS)]
    payload["non_goals"] = [shared + f"-non-goal-{index:02d}" for index in range(MAX_ITEMS)]
    payload["acceptance_checks"] = [
        shared + f"-acceptance-{index:02d}" for index in range(MAX_ITEMS)
    ]

    fitted = fit_provider_planning_spec(payload)
    normalized = json.loads(fitted.canonical_json)
    normalized.pop("version")
    reparsed, problems = validate_planning_spec(normalized)

    assert problems == () and reparsed is not None
    assert len(set(reparsed.behavior)) == len(reparsed.behavior) == MAX_ITEMS
    assert len(set(reparsed.non_goals)) == len(reparsed.non_goals) == MAX_ITEMS
    assert len(set(reparsed.acceptance_checks)) == len(reparsed.acceptance_checks) == MAX_ITEMS
    assert 7_900 <= len(fitted.canonical_json) <= MAX_CANONICAL_CHARS


def test_challenge_fitting_preserves_distinct_shared_prefix_findings() -> None:
    shared = "shared-finding-" + "f" * 470
    challenge = {
        "version": 1,
        "planning_spec_hash": "c" * 64,
        "planner_provider": "planner",
        "challenger_provider": "challenger",
        "verdict": "revise",
        "findings": [
            {"kind": "missing-test", "summary": shared + f"-{index:02d}"}
            for index in range(MAX_ITEMS)
        ],
        "required_decisions": [],
    }

    fitted = fit_provider_planning_challenge(challenge)

    assert len({item.summary for item in fitted.challenge.findings}) == MAX_ITEMS
    assert len(fitted.canonical_json) <= MAX_CANONICAL_CHARS


def _challenge_at_canonical_size(target: int) -> dict:
    payload = {
        "version": 1,
        "planning_spec_hash": "c" * 64,
        "planner_provider": "planner",
        "challenger_provider": "challenger",
        "verdict": "accept",
        "findings": [
            {"kind": "missing-test", "summary": f"{index:02d}"}
            for index in range(MAX_ITEMS)
        ],
        "required_decisions": [],
    }
    current = len(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    remaining = target - current
    for finding in payload["findings"]:
        growth = min(remaining, 500 - len(finding["summary"]))
        finding["summary"] += "x" * growth
        remaining -= growth
    assert remaining == 0
    assert len(json.dumps(payload, sort_keys=True, separators=(",", ":"))) == target
    return payload


@pytest.mark.parametrize(("size", "valid"), [(7_999, True), (8_000, True), (8_001, False)])
def test_challenge_canonical_boundary_is_exact(size: int, valid: bool) -> None:
    challenge, problems = validate_planning_challenge(_challenge_at_canonical_size(size))

    assert (challenge is not None) is valid
    assert (not problems) is valid
    if not valid:
        assert problems == (
            f"planning challenge is {size} characters canonicalized; the limit is {MAX_CANONICAL_CHARS}",
        )


def test_unknown_fields_duplicates_and_non_objects_are_rejected():
    payload = _payload()
    payload["approved"] = True
    payload["behavior"] = ["same", "same"]
    problems = _problems(payload)
    assert "unknown field: approved" in problems
    assert "behavior contains duplicate entries" in problems
    assert _problems([]) == ("planning spec must be a JSON object",)


def test_freeze_raises_with_every_problem():
    with pytest.raises(PlanningSpecError) as caught:
        freeze_planning_spec({})
    assert len(caught.value.problems) > 3


def typed_challenge(**changes):
    payload = dict(version=2, planning_spec_hash='c' * 64, planner_provider='planner',
        challenger_provider='challenger', verdict='needs-human-decision', findings=[],
        required_decisions=[], decision_requests=[dict(key='role.schema', requirement_id='REQ-5')])
    return dict(payload, **changes)


def test_typed_only_challenge_retains_original_version_and_identity():
    payload = typed_challenge()
    frozen = freeze_planning_challenge(payload)
    assert frozen.version == 2 and frozen.challenge.version == 2
    assert frozen.challenge.required_decisions == ()
    assert frozen.challenge.decision_requests[0].key == 'role.schema'
    assert freeze_planning_challenge(json.loads(frozen.canonical_json)) == frozen
    assert fit_provider_planning_challenge(payload) == frozen


@pytest.mark.parametrize('changes', [
    {'verdict': 'accept'}, {'verdict': 'accept', 'decision_requests': [], 'findings': [{'kind': 'missing-test', 'summary': 'Missing test'}]},
    {'verdict': 'revise', 'findings': [{'kind': 'scope-risk', 'summary': 'Revise'}]},
    {'verdict': 'revise', 'decision_requests': [], 'required_decisions': ['choose'], 'findings': [{'kind': 'scope-risk', 'summary': 'Revise'}]},
    {'decision_requests': []}, {'decision_requests': None}, {'version': True}, {'version': 3},
    {'decision_requests': [{'key': 'role.schema', 'requirement_id': 'REQ-5', 'value': True}]},
    {'decision_requests': [{'key': 'bad/key', 'requirement_id': 'REQ-5'}]},
    {'decision_requests': [{'key': 'a', 'requirement_id': 'REQ-5'}, {'key': 'a', 'requirement_id': 'REQ-6'}]},
    {'decision_requests': [{'key': f'key-{i}', 'requirement_id': 'REQ-5'} for i in range(101)]},
])
def test_typed_challenge_rejects_contradictions_and_invalid_requests(changes):
    with pytest.raises(PlanningSpecError):
        freeze_planning_challenge(typed_challenge(**changes))


def test_v2_requires_explicit_request_list_and_v1_cannot_carry_typed_authority():
    payload = typed_challenge()
    del payload['decision_requests']
    with pytest.raises(PlanningSpecError):
        freeze_planning_challenge(payload)
    with pytest.raises(PlanningSpecError):
        freeze_planning_challenge(typed_challenge(version=1))


@pytest.mark.parametrize(('missing', 'free_text', 'expected'), [
    (False, False, 'revise'), (True, False, 'needs-human-decision'),
    (False, True, 'needs-human-decision'), (True, True, 'needs-human-decision'),
])
def test_effective_answer_preserves_challenge_and_holds_any_unresolved_choice(tmp_path, monkeypatch, missing, free_text, expected):
    from stagemesh import approved_decisions
    from stagemesh.persistence import Store
    from stagemesh.spec_planning import effective_planning_decision

    requests = [dict(key='role.schema', requirement_id='REQ-5'), dict(key='second', requirement_id='REQ-6')]
    frozen = freeze_planning_challenge(typed_challenge(decision_requests=requests, required_decisions=['Product choice'] if free_text else []))
    original = frozen.canonical_json

    def answer(project, store, task, key, requirement, **kwargs):
        if missing and key == 'second':
            raise approved_decisions.ApprovedDecisionError('decision_unanswered')
        return dict(fact=dict(key=key, requirement_id=requirement, value=True), fact_digest='a' * 64)

    monkeypatch.setattr(approved_decisions, 'resolve_approved_decision', answer)
    store = Store(tmp_path / 'state.db')
    store.migrate()
    try:
        effective = effective_planning_decision(tmp_path, store, '5', frozen, change='caller-schema', task_type='python-api')
        assert effective.verdict == expected
        assert effective.original_challenge_hash == frozen.digest
        assert len(effective.approved_answers) == (1 if missing else 2)
        assert bool(effective.unresolved_requests) == missing
        assert frozen.canonical_json == original and frozen.challenge.verdict == 'needs-human-decision'
        assert store.conn.execute('SELECT COUNT(*) FROM executions').fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize("mutation", [None, "decision", "unknown", "receipt", "authority", "challenge"])
def test_operation_planning_uses_strict_accountable_approval(tmp_path, mutation):
    from test_accountable_planning_approval import BASELINE, CONTRACT, Lifecycle

    from stagemesh.provider_operations import OperationRefusal, _digest, _implementation_planning
    from stagemesh.spec_planning import (
        BOUNDARY_PICKUP,
        planning_artifact_paths,
        planning_challenge_path,
    )
    fixture = Lifecycle(tmp_path)
    try:
        fixture.approve()
        approval_path = planning_artifact_paths(fixture.root, fixture.task_id)[1]
        artifact = json.loads(approval_path.read_text(encoding="utf-8"))
        assert artifact["version"] == 2 and artifact["decision"] == "approve" and "approved" not in artifact
        if mutation in {"decision", "unknown", "authority"}:
            changed = dict(artifact)
            changed.update({"decision": "reject"} if mutation == "decision" else
                           {"approved": True} if mutation == "unknown" else {"authority_id": "owner:other"})
            approval_path.write_text(json.dumps(changed), encoding="utf-8")
        elif mutation == "receipt":
            fixture.store.conn.execute("DELETE FROM audit_events WHERE event_type='planning_approval_recorded'")
            fixture.store.conn.commit()
        elif mutation == "challenge":
            path = planning_challenge_path(fixture.root, fixture.task_id)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload.update(verdict="needs-human-decision", required_decisions=["Unresolved"])
            path.write_text(json.dumps(payload), encoding="utf-8")
        if mutation is None:
            result = _implementation_planning(fixture.store, fixture.root, fixture.task_id, BASELINE, CONTRACT,
                                              boundary=BOUNDARY_PICKUP)
            assert result == (artifact["planning_spec_hash"], artifact["planning_challenge_hash"], _digest(artifact))
        else:
            with pytest.raises(OperationRefusal):
                _implementation_planning(fixture.store, fixture.root, fixture.task_id, BASELINE, CONTRACT,
                                         boundary=BOUNDARY_PICKUP)
    finally:
        fixture.store.close()


@pytest.fixture
def operation_approved_project(tmp_path, request):
    from test_accountable_planning_approval import Lifecycle
    from test_planning_execution import _governed_config, _script
    from test_run_ready import _project

    from stagemesh.contract_binding import bind_task_contract
    from stagemesh.git import GitWorkspace
    from stagemesh.persistence import Store
    project = _project(tmp_path, ["T-1"], config=_governed_config(_script(tmp_path)))
    if getattr(request, "param", False):
        manifest = project / ".stagemesh/contracts/T-1.json"
        value = json.loads(manifest.read_text(encoding="utf-8"))
        value["allowed_files"] = ["stagemesh-task-x.txt"]
        manifest.write_text(json.dumps(value), encoding="utf-8")
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    task = store.upsert_task("bounded task", source="github", source_id="T-1")
    baseline = GitWorkspace(project).head()
    store.set_task_baseline(task, baseline)
    bind_task_contract(store, project, task, baseline)
    contract = dict(store.task_contract(task))
    lifecycle = Lifecycle.__new__(Lifecycle)
    lifecycle.root, lifecycle.store, lifecycle.task_id = project, store, task
    (project / ".stagemesh" / "planning").mkdir(exist_ok=True)
    lifecycle.write_plan({"behavior": ["Bounded change"], "affected_paths": ["stagemesh-task-x.txt"],
                          "acceptance_checks": ["smoke"], "baseline_sha": baseline,
                          "contract_hash": contract["digest"]})
    lifecycle.approve()
    try:
        yield lifecycle, baseline, contract
    finally:
        store.close()


@pytest.mark.parametrize(("role", "mutation"), [
    (role, mutation)
    for role in ("IMPLEMENT", "REVIEW_NORMAL", "REVIEW_ADVERSE")
    for mutation in (None, "actor_conflict", "missing_planner", "receipt", "authority", "artifact_drift", "input_digest")
] + [(role, "missing_implementer") for role in ("REVIEW_NORMAL", "REVIEW_ADVERSE")])
def test_operation_reservation_checks_actual_selected_actor_and_current_approval(operation_approved_project, role, mutation):
    from stagemesh.config import load_config
    from stagemesh.domain import ExecutionKind
    from stagemesh.provider_operations import (
        OperationRefusal,
        current_implementation_inputs,
        current_review_inputs,
        reserve_attempt,
    )
    from stagemesh.review_identity import command_snapshot
    from stagemesh.spec_planning import planning_artifact_paths
    fixture, baseline, contract = operation_approved_project
    store, project, task = fixture.store, fixture.root, fixture.task_id
    if role == "IMPLEMENT":
        assert store.conn.execute("SELECT COUNT(*) FROM executions WHERE kind='IMPLEMENTATION'").fetchone()[0] == 0
        inputs = current_implementation_inputs(store, project, task)
    else:
        candidate = "d" * 40
        store.add_candidate(task, candidate, "fixture-builder", True)
        store.bind_contract(task, candidate, baseline, 1, contract["digest"], contract["canonical_json"])
        fixture.run(ExecutionKind.IMPLEMENTATION, "fixture-builder", candidate)
        inputs = current_review_inputs(store, project, task, candidate, role)
        assert store.conn.execute("SELECT COUNT(*) FROM executions WHERE actor='fixture-reviewer'").fetchone()[0] == 0
    provider = "fixture-builder" if role == "IMPLEMENT" else "fixture-reviewer"
    if mutation == "actor_conflict":
        provider = load_config(project).approval_authority.approver_id
    elif mutation == "missing_planner":
        store.conn.execute("DELETE FROM audit_events WHERE event_type='planning.spec_produced'")
    elif mutation == "input_digest":
        from dataclasses import replace
        inputs = replace(inputs, approval_digest="f" * 64)
    elif mutation == "missing_implementer":
        store.conn.execute("UPDATE executions SET status='FAILED' WHERE kind='IMPLEMENTATION'")
    elif mutation == "receipt":
        store.conn.execute("DELETE FROM audit_events WHERE event_type='planning_approval_recorded'")
    elif mutation == "authority":
        path = project / ".stagemesh" / "config.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["planning_gate"]["approval_authority"]["approver_id"] = "owner:changed"
        path.write_text(json.dumps(config), encoding="utf-8")
    elif mutation == "artifact_drift":
        path = planning_artifact_paths(project, task)[0]
        plan = json.loads(path.read_text(encoding="utf-8"))
        plan["behavior"].append("Changed after authority collection")
        path.write_text(json.dumps(plan), encoding="utf-8")
    store.conn.commit()
    before = store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0]
    command = command_snapshot(provider, ["synthetic", provider])
    if mutation is None:
        intent = reserve_attempt(store, inputs, claim_id=None, command=command)
        assert store.conn.execute("SELECT actor FROM executions WHERE id=?", (intent.execution_id,)).fetchone()[0] == provider
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == before + 1
    else:
        with pytest.raises(OperationRefusal):
            reserve_attempt(store, inputs, claim_id=None, command=command)
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == before


def test_operation_approval_cannot_reserve_without_store_bound_project(operation_approved_project, tmp_path):
    from stagemesh.persistence import Store
    from stagemesh.provider_operations import (
        OperationRefusal,
        current_implementation_inputs,
        reserve_attempt,
    )
    from stagemesh.review_identity import command_snapshot
    fixture, _, _ = operation_approved_project
    inputs = current_implementation_inputs(fixture.store, fixture.root, fixture.task_id)
    detached = Store(tmp_path / "detached.db")
    detached.migrate()
    detached.upsert_task("detached", source="github", source_id=fixture.task_id)
    try:
        with pytest.raises(OperationRefusal, match="operation_project_invalid"):
            reserve_attempt(detached, inputs, claim_id=None, command=command_snapshot("builder", ["synthetic"]))
        assert detached.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
    finally:
        detached.close()


@pytest.fixture
def exhausted_infrastructure_operation(operation_approved_project, monkeypatch):
    import time
    from test_recovery_ledger import _synthetic_infrastructure_receipts
    from stagemesh.domain import ExecutionStatus, Stage
    from stagemesh.provider_infrastructure_recovery import WINDOWS_EPOCH_SECONDS
    from stagemesh import provider_infrastructure_recovery as recovery
    from stagemesh.provider_operations import bind_process, current_implementation_inputs, finish_attempt, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    from stagemesh.workspaces import prepare_task_workspace

    fixture, _, _ = operation_approved_project
    store, project, task = fixture.store, fixture.root, fixture.task_id
    store.advance_task(task, Stage.IMPLEMENT)
    worktree = prepare_task_workspace(project, task)
    operation = current_implementation_inputs(store, project, task)
    monkeypatch.setattr(recovery, "_verified_runtime", lambda: "f" * 40)
    builder = command_snapshot("fixture-builder", ["synthetic", "builder"])
    first = reserve_attempt(store, operation, claim_id=None, command=builder)
    bind_process(store, first, pid=1234, boot_id="synthetic", executable="synthetic",
                 process_create_time=(time.time() - 6 + WINDOWS_EPOCH_SECONDS) * 10_000_000)
    finish_attempt(store, first, ExecutionStatus.FAILED, result="implementation_failure")
    store.add_audit_event("task.implementation_unsuccessful", {
        "task_id": task, "execution_id": first.execution_id, "candidate_sha": None,
        "reason": "implementation_failure", "provider_output": (
            "Warning: no stdin data received in 3s. "
            "Error: Input must be provided either through stdin or as a prompt argument."
        ),
    })
    second = reserve_attempt(store, operation, claim_id=None,
                             command=command_snapshot("fixture-fallback", ["synthetic", "fallback"]))
    finish_attempt(store, second, ExecutionStatus.FAILED, result="provider_timeout")
    evidence = _synthetic_infrastructure_receipts(project.parent / "correction-evidence", monkeypatch)
    return fixture, operation, builder, worktree, evidence


@pytest.mark.parametrize("outcome", ["failure", "unknown", "unstarted"])
def test_infrastructure_recovery_preserves_two_attempts_and_reserves_once(exhausted_infrastructure_operation, outcome):
    from stagemesh.domain import ExecutionStatus
    from stagemesh.persistence import Store
    from stagemesh.provider_infrastructure_recovery import APPROVAL_EVENT, authorize
    from stagemesh.provider_operations import (
        EVENT, OperationRefusal, cancel_unstarted, finish_attempt, reserve_attempt,
    )

    fixture, operation, builder, _, evidence = exhausted_infrastructure_operation
    store, project, task = fixture.store, fixture.root, fixture.task_id
    original = store.conn.execute("SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid", (EVENT,)).fetchall()
    with pytest.raises(OperationRefusal, match="operation_exhausted"):
        reserve_attempt(store, operation, claim_id=None, command=builder)

    preview = authorize(store, project, task, evidence, None)
    assert not preview["recorded"]
    assert list(store.task_audit_events(APPROVAL_EVENT, task)) == []
    with pytest.raises(OperationRefusal, match="infrastructure_recovery_approval_changed"):
        authorize(store, project, task, evidence, "1" * 64)
    assert authorize(store, project, task, evidence, preview["approval_digest"])["recorded"]
    assert authorize(store, project, task, evidence, preview["approval_digest"])["recorded"]
    assert len(list(store.task_audit_events(APPROVAL_EVENT, task))) == 1

    claim = store.acquire_claim(task, 'fixture-work')
    assert claim is not None
    reopened = Store(store.db_path)
    try:
        successor = reserve_attempt(reopened, operation, claim_id=claim, command=builder)
        assert successor.attempt == 1
        assert successor.operation_digest != operation.operation_digest
        assert reopened.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid", (EVENT,),
        ).fetchall()[:len(original)] == original
        if outcome == "failure":
            finish_attempt(reopened, successor, ExecutionStatus.FAILED, result="fixture failure")
        elif outcome == "unstarted":
            cancel_unstarted(reopened, successor, result="provider_unavailable")
    finally:
        reopened.close()
    with pytest.raises(OperationRefusal, match="operation_unknown" if outcome == "unknown" else "operation_exhausted"):
        reserve_attempt(store, operation, claim_id=claim, command=builder)
    assert len(list(store.task_audit_events(APPROVAL_EVENT, task))) == 1
    assert store.conn.execute("SELECT COUNT(*) FROM executions WHERE kind='IMPLEMENTATION'").fetchone()[0] == 3


@pytest.mark.parametrize(("condition", "refusal"), [
    ("evidence", "infrastructure_recovery_evidence_unproven"),
    ("owner", "infrastructure_recovery_owner_active"),
    ("candidate", "operation_candidate_recorded"),
    ("checkout", "infrastructure_recovery_worktree_unverified"),
    ("provider", "operator_decision"),
    ("source", "infrastructure_recovery_source_unverified"),
])
def test_infrastructure_recovery_refuses_unproven_eligibility(exhausted_infrastructure_operation, monkeypatch, condition, refusal):
    from stagemesh import provider_infrastructure_recovery as recovery
    from stagemesh.provider_operations import OperationRefusal

    fixture, _, _, worktree, evidence = exhausted_infrastructure_operation
    store, project, task = fixture.store, fixture.root, fixture.task_id
    if condition == "evidence":
        store.conn.execute("DELETE FROM audit_events WHERE event_type='task.implementation_unsuccessful'")
        store.conn.commit()
    elif condition == "owner":
        assert store.acquire_claim(task, "fixture-work")
    elif condition == "candidate":
        store.add_candidate(task, "d" * 40, "fixture-builder", True)
    elif condition == "checkout":
        (worktree / "uncommitted.txt").write_text("unrecorded candidate")
    elif condition == "provider":
        monkeypatch.setenv(recovery.PROVIDER_PROCESS_ENV, "1")
    else:
        def unverified():
            raise OperationRefusal(refusal)
        monkeypatch.setattr(recovery, "_verified_runtime", unverified)
    with pytest.raises(OperationRefusal, match=refusal):
        recovery.authorize(store, project, task, evidence, None)
    assert list(store.task_audit_events(recovery.APPROVAL_EVENT, task)) == []


def test_infrastructure_recovery_approval_refuses_runtime_drift(exhausted_infrastructure_operation, monkeypatch):
    from stagemesh import provider_infrastructure_recovery as recovery
    from stagemesh.provider_operations import AUTH_EVENT, OperationRefusal, reserve_attempt

    fixture, operation, builder, _, evidence = exhausted_infrastructure_operation
    store, project, task = fixture.store, fixture.root, fixture.task_id
    preview = recovery.authorize(store, project, task, evidence, None)
    recovery.authorize(store, project, task, evidence, preview["approval_digest"])
    monkeypatch.setattr(recovery, "_verified_runtime", lambda: "e" * 40)

    with pytest.raises(OperationRefusal, match="infrastructure_recovery_approval_changed"):
        reserve_attempt(store, operation, claim_id=None, command=builder)
    assert list(store.task_audit_events(AUTH_EVENT, task)) == []


def test_infrastructure_recovery_authorization_is_atomic_under_competing_reservations(exhausted_infrastructure_operation):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from stagemesh import provider_infrastructure_recovery as recovery
    from stagemesh.persistence import Store
    from stagemesh.provider_operations import AUTH_EVENT, OperationRefusal, reserve_attempt

    fixture, operation, builder, _, evidence = exhausted_infrastructure_operation
    store, project, task = fixture.store, fixture.root, fixture.task_id
    preview = recovery.authorize(store, project, task, evidence, None)
    recovery.authorize(store, project, task, evidence, preview["approval_digest"])
    rendezvous = Barrier(2, timeout=8)

    def race():
        worker = Store(store.db_path)
        try:
            rendezvous.wait()
            return reserve_attempt(worker, operation, claim_id=None, command=builder).attempt
        except OperationRefusal as exc:
            return exc.code
        finally:
            worker.close()

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(race) for _ in range(2)]
        assert {future.result(timeout=15) for future in futures} == {1, "operation_unknown"}
    assert len(list(store.task_audit_events(AUTH_EVENT, task))) == 1


def test_infrastructure_recovery_requires_exact_archived_receipts(exhausted_infrastructure_operation):
    from stagemesh import provider_infrastructure_recovery as recovery
    from stagemesh.provider_operations import AUTH_EVENT, OperationRefusal, reserve_attempt

    fixture, operation, builder, _, evidence = exhausted_infrastructure_operation
    store, project, task = fixture.store, fixture.root, fixture.task_id
    receipt = evidence / "review-audit-index.out.log"
    content = receipt.read_bytes()
    receipt.unlink()
    with pytest.raises(OperationRefusal, match="infrastructure_recovery_evidence_unverified"):
        recovery.authorize(store, project, task, evidence, None)
    receipt.write_bytes(content)
    preview = recovery.authorize(store, project, task, evidence, None)
    recovery.authorize(store, project, task, evidence, preview["approval_digest"])
    receipt.write_bytes(content + b" altered")
    with pytest.raises(OperationRefusal, match="infrastructure_recovery_evidence_unverified"):
        reserve_attempt(store, operation, claim_id=None, command=builder)
    assert list(store.task_audit_events(AUTH_EVENT, task)) == []


def test_infrastructure_recovery_rolls_back_consumption_if_intent_publication_fails(exhausted_infrastructure_operation, monkeypatch):
    from stagemesh import provider_infrastructure_recovery as recovery, provider_operations as operations

    fixture, operation, builder, _, evidence = exhausted_infrastructure_operation
    store, project, task = fixture.store, fixture.root, fixture.task_id
    preview = recovery.authorize(store, project, task, evidence, None)
    recovery.authorize(store, project, task, evidence, preview["approval_digest"])

    def interrupt(*args, **fields):
        assert list(store.task_audit_events(operations.AUTH_EVENT, task))
        raise RuntimeError("interrupted before durable intent")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(operations, "_append", interrupt)
        with pytest.raises(RuntimeError, match="interrupted before durable intent"):
            operations.reserve_attempt(store, operation, claim_id=None, command=builder)
    assert list(store.task_audit_events(operations.AUTH_EVENT, task)) == []
    assert store.conn.execute("SELECT COUNT(*) FROM executions WHERE kind='IMPLEMENTATION'").fetchone()[0] == 2
    assert operations.reserve_attempt(store, operation, claim_id=None, command=builder).attempt == 1


def test_infrastructure_recovery_supersedes_only_the_exact_unused_grant(exhausted_infrastructure_operation, monkeypatch):
    from stagemesh import provider_infrastructure_recovery as recovery
    from stagemesh.domain import ExecutionStatus
    from stagemesh.provider_operations import OperationRefusal, finish_attempt, reserve_attempt

    fixture, operation, builder, _, evidence = exhausted_infrastructure_operation
    store, project, task = fixture.store, fixture.root, fixture.task_id
    original = recovery.authorize(store, project, task, evidence, None)
    prior = original["approval_digest"]
    recovery.authorize(store, project, task, evidence, prior)
    before = list(store.task_audit_events(recovery.APPROVAL_EVENT, task))

    monkeypatch.setattr(recovery, "_verified_runtime", lambda: "e" * 40)
    with pytest.raises(OperationRefusal, match="infrastructure_recovery_approval_changed"):
        recovery.authorize(store, project, task, evidence, None)
    with pytest.raises(OperationRefusal, match="infrastructure_recovery_replacement_invalid"):
        recovery.authorize(store, project, task, evidence, None, supersede=prior)

    monkeypatch.setattr(recovery.GitFacts, "is_ancestor", lambda self, older, newer: (older, newer) == ("f" * 40, "e" * 40))
    with pytest.raises(OperationRefusal, match="infrastructure_recovery_replacement_invalid"):
        recovery.authorize(store, project, task, evidence, None, supersede="a" * 64)
    replacement = recovery.authorize(store, project, task, evidence, None, supersede=prior)
    assert replacement["supersedes"] == prior and replacement["approval_digest"] != prior
    assert list(store.task_audit_events(recovery.APPROVAL_EVENT, task)) == before

    for _ in range(2):
        assert recovery.authorize(store, project, task, evidence, replacement["approval_digest"], supersede=prior)["recorded"]
    assert list(store.task_audit_events(recovery.APPROVAL_EVENT, task))[:1] == before
    assert len(recovery.approvals(store, task)) == 2

    monkeypatch.setattr(recovery, "_verified_runtime", lambda: "f" * 40)
    with pytest.raises(OperationRefusal, match="infrastructure_recovery_approval_changed"):
        reserve_attempt(store, operation, claim_id=None, command=builder)
    monkeypatch.setattr(recovery, "_verified_runtime", lambda: "e" * 40)
    successor = reserve_attempt(store, operation, claim_id=None, command=builder)
    assert successor.attempt == 1 and successor.operation_digest != operation.operation_digest
    finish_attempt(store, successor, ExecutionStatus.FAILED, result="fixture failure")
    with pytest.raises(OperationRefusal, match="infrastructure_recovery_scope_invalid"):
        recovery.authorize(store, project, task, evidence, None, supersede=prior)
    assert len(recovery.approvals(store, task)) == 2


@pytest.mark.parametrize("operation_approved_project", [True], indirect=True)
def test_checkpoint_continuation_preserves_consumed_successor_and_one_start(exhausted_infrastructure_operation, monkeypatch):
    import time

    from stagemesh import provider_infrastructure_recovery as recovery, provider_operations as operations
    from stagemesh.autonomy.destructive_git import execute_preserved_cleanup
    from stagemesh.domain import ExecutionKind, ExecutionStatus
    from stagemesh.git import GitWorkspace
    from stagemesh.persistence import Store
    from stagemesh.workspace_guard import owned_workspace

    fixture, inputs, builder, worktree, correction = exhausted_infrastructure_operation
    store, project, task = fixture.store, fixture.root, fixture.task_id
    preview = recovery.authorize(store, project, task, correction, None)
    recovery.authorize(store, project, task, correction, preview["approval_digest"])
    claim = store.acquire_claim(task, "previous")
    previous = operations.reserve_attempt(store, inputs, claim_id=claim, command=builder)
    operations.bind_process(store, previous, pid=9876, boot_id="synthetic", executable="synthetic", process_create_time=time.time())
    operations.finish_attempt(store, previous, ExecutionStatus.FAILED, result="provider_timeout")
    (worktree / "stagemesh-task-x.txt").write_text("partial\n", encoding="utf-8")
    archived = execute_preserved_cleanup(store, project, task, worktree, inputs.baseline_sha,
        "discard a failed provider's partial edits only after preserving them")
    assert archived.completed and archived.preserved_ref
    checkpoint = GitWorkspace(project).run("rev-parse", archived.preserved_ref).stdout.strip()
    store.release_claim(claim)
    monkeypatch.setattr(recovery, "_checkpoint_runtime", lambda: "e" * 40)
    original_history = operations._history(store)
    original_authorizations = operations._authorizations(store)
    with pytest.raises(operations.OperationRefusal, match="checkpoint_source_invalid"):
        recovery.authorize_checkpoint(store, project, task, inputs.baseline_sha, 120, 20, "Finish scoped file.", None)
    (worktree / "outside.txt").write_text("must not be seeded\n", encoding="utf-8")
    outside = execute_preserved_cleanup(store, project, task, worktree, inputs.baseline_sha,
        "discard a failed provider's partial edits only after preserving them")
    assert outside.completed and outside.preserved_ref
    outside_sha = GitWorkspace(project).run("rev-parse", outside.preserved_ref).stdout.strip()
    with pytest.raises(operations.OperationRefusal, match="checkpoint_source_invalid"):
        recovery.authorize_checkpoint(store, project, task, outside_sha, 120, 20, "Finish scoped file.", None)

    args = (store, project, task, checkpoint, 120, 20, "Finish scoped file.")
    decision = recovery.authorize_checkpoint(*args, None)
    assert decision["recovery_grant"] == preview["approval_digest"]
    assert decision["terminal_digest"] == original_history[-1]["digest"]
    assert decision["manifest"] == ["stagemesh-task-x.txt"]
    with pytest.raises(operations.OperationRefusal, match="checkpoint_approval_digest_mismatch"):
        recovery.authorize_checkpoint(*args, "1" * 64)
    recovery.authorize_checkpoint(*args, decision["approval_digest"])
    store.add_audit_event("autonomy.decision", {"task_id": task, "condition": "DESTRUCTIVE_GIT_OPERATION_REQUESTED"})
    claim = store.acquire_claim(task, "continuation")
    with pytest.raises(operations.OperationRefusal, match="checkpoint_window_required"):
        operations.reserve_attempt(store, inputs, claim_id=claim, command=builder)
    assert operations._authorizations(store) == original_authorizations

    window_at = time.time() + 90
    with monkeypatch.context() as fail_before_reservation:
        def refuse_intent(*args, **kwargs):
            raise RuntimeError("interrupted before durable intent")

        fail_before_reservation.setattr(operations, "_append", refuse_intent)
        with pytest.raises(RuntimeError, match="interrupted before durable intent"):
            operations.reserve_attempt(store, inputs, claim_id=claim, command=builder, checkpoint_window_at=window_at)
    assert operations._authorizations(store) == original_authorizations
    with owned_workspace(store, project, task, ExecutionKind.IMPLEMENTATION, claim_id=claim) as lease:
        continuation = operations.reserve_attempt(store, inputs, claim_id=claim, command=builder,
                                                  checkpoint_window_at=window_at)
        lease.bind_before_launch(continuation.execution_id)
        grant = continuation.checkpoint
        assert grant is not None and grant["absolute_at"] == window_at - 5
        lease.seed_checkpoint(grant["checkpoint"], grant["checkpoint_paths"])
        assert (lease.path / "stagemesh-task-x.txt").read_text(encoding="utf-8") == "partial\n"
        assert GitWorkspace(lease.path).head() == inputs.baseline_sha
        lease.check("before_agent")
        reopened = Store(store.db_path)
        try:
            assert operations._history(reopened)[:-1] == original_history
            assert operations._authorizations(reopened)[:-1] == original_authorizations
            assert recovery.checkpoint_requires_draft(reopened, task)
            with pytest.raises(operations.OperationRefusal, match="operation_(unknown|exhausted)"):
                operations.reserve_attempt(reopened, inputs, claim_id=claim, command=builder,
                                           checkpoint_window_at=window_at + 600)
        finally:
            reopened.close()

        operations.bind_process(store, continuation, pid=9877, boot_id="synthetic", executable="synthetic", process_create_time=time.time())
        (lease.path / "stagemesh-task-x.txt").write_text("completed\n", encoding="utf-8")
        lease.after_agent()
        candidate = GitWorkspace(lease.path).commit_all("Complete the checkpoint in the fixture.")
        store.add_candidate(task, candidate, "fixture-builder", durable_handoff=True)
        from stagemesh.review_identity import command_snapshot, record_implementation_identity, require_independent_implementation_lineage

        record_implementation_identity(store, task, candidate, continuation.execution_id, builder)
        operations.finish_attempt(store, continuation, ExecutionStatus.SUCCEEDED, candidate_sha=candidate)
        independent = command_snapshot("fixture-reviewer", ["independent-fixture"])
        lineage = require_independent_implementation_lineage(store, task, candidate, independent)
        assert len(lineage["lineage_origins"]) == 4
        assert {previous.execution_id, continuation.execution_id} <= {item["execution_id"] for item in lineage["lineage_origins"]}
        with pytest.raises(operations.OperationRefusal, match="operation_review_not_independent"):
            require_independent_implementation_lineage(store, task, candidate, builder)
        lease.seal(candidate)
    assert GitWorkspace(project).run("rev-parse", archived.preserved_ref).stdout.strip() == checkpoint
    assert len([item for item in operations._history(store) if item['event'] == 'intent']) == 4
