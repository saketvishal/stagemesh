from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

import pytest
from test_run_ready import _project, _run
from test_spec_planning_gate import _contract_digest, _spec

import stagemesh.cli as cli_module
from stagemesh.config import ConfigValidationError, load_config
from stagemesh.git import GitWorkspace
from stagemesh.persistence import Store
from stagemesh.planning_execution import (
    CHALLENGER_RECEIPT,
    PLANNER_RECEIPT,
    PLANNING_PROTOCOL_RETRY,
    PlanningExecutionError,
    _freeze_planner,
    planning_execution_receipts,
)
from stagemesh.recovery import task_doctor
from stagemesh.run_window import WindowOptions, planned_selection, run_window
from stagemesh.runtime_freshness import RuntimeFreshness
from stagemesh.spec_planning import (
    CONTRACT_AWARE_CHALLENGE_CUTOVER_EPOCH,
    MAX_AUTOMATIC_PLANNING_REVISIONS,
    NEXT_APPROVE_SPEC,
    NEXT_REVISE_SPEC,
    PLANNING_CHALLENGE_RETIRED_EVENT,
    PLANNING_CHALLENGE_REVIEW_PROTOCOL_VERSION,
    PLANNING_REVISION_ABORTED_EVENT,
    PLANNING_REVISION_COMPLETED_EVENT,
    PLANNING_REVISION_INTENT_EVENT,
    PlanningChallengeRefreshRefusal,
    freeze_planning_challenge,
    freeze_planning_spec,
    load_planning_artifacts,
    load_planning_challenge,
    planning_artifact_paths,
    publish_automatic_planning_revision,
    retire_planning_challenge,
)
from stagemesh.survivor_wave import INTEGRATION_LOCAL, STAGING_REF, RunResult, WaveHooks

PROVIDER = r'''
import json, pathlib, sys
mode = sys.argv[1]
prompt = sys.stdin.read()
if mode == "mutate":
    pathlib.Path("README.md").write_text("provider-local mutation\n", encoding="utf-8")
if mode in {
    "planner",
    "mutate",
    "wrapped-planner",
    "aggregate-planner",
    "invalid-revision-spec-refs",
    "always-invalid-spec-refs",
}:
    payload = {
        "behavior": ["Keep the requested behavior bounded"],
        "non_goals": ["Do not widen the contract"],
        "affected_paths": ["README.md"],
        "acceptance_checks": ["inspect the exact candidate"],
        "decisions": [],
        "spec_refs": [],
    }
    if "Independent review findings:" in prompt:
        payload["behavior"].append("Incorporate independent review findings")
        if "Incorporate independent review findings" in prompt:
            payload["behavior"].append("Resolve follow-up review findings")
    correction = "StageMesh rejected the previous response" in prompt
    if mode == "invalid-revision-spec-refs" and "Independent review findings:" in prompt:
        payload["spec_refs"] = ["README.md"] if correction else ["C:/outside/spec.md"]
    elif mode == "always-invalid-spec-refs":
        payload["spec_refs"] = ["Issue #137 and PR #139", "README.md for context"]
    if mode == "wrapped-planner":
        print("Here is the requested object:\n```json\n" + json.dumps(payload) + "\n```")
    elif mode == "aggregate-planner":
        payload["behavior"] = [f"behavior-{index:02d}-" + "b" * 120 for index in range(20)]
        payload["non_goals"] = [f"non-goal-{index:02d}-" + "n" * 120 for index in range(20)]
        payload["acceptance_checks"] = [f"check-{index:02d}-" + "c" * 120 for index in range(20)]
        print(json.dumps(payload))
    else:
        print(json.dumps(payload))
elif mode in {
    "challenger",
    "wrapped-challenger",
    "ambiguous-challenger",
    "aggregate-challenger",
    "array-prose-challenger",
    "escaped-challenger",
    "nested-duplicate-challenger",
    "truncated-array-challenger",
    "invalid-kind-once",
    "always-invalid-kind",
}:
    payload = {
        "verdict": "accept",
        "findings": [{"kind": "missing-test", "summary": "Inspect README explicitly"}],
        "required_decisions": [],
    }
    if mode == "challenger" and "Include decision_requests" in prompt:
        payload["findings"] = []
        payload["decision_requests"] = []
    correction = "StageMesh rejected the previous response" in prompt
    if mode == "invalid-kind-once" and not correction:
        payload["findings"] = [
            {"kind": "accessibility-risk", "summary": "Verify narrow screen behavior"},
            {"kind": "performance-risk", "summary": "Verify fixture loading cost"},
        ]
        print(json.dumps(payload))
    elif mode == "always-invalid-kind":
        payload["findings"] = [
            {"kind": "accessibility-risk", "summary": "Verify narrow screen behavior"},
        ]
        print(json.dumps(payload))
    elif mode == "wrapped-challenger":
        print("Independent challenge complete.\n```json\n" + json.dumps(payload) + "\n```\nEnd.")
    elif mode == "ambiguous-challenger":
        print(json.dumps(payload) + "\n" + json.dumps({**payload, "verdict": "revise"}))
    elif mode == "aggregate-challenger":
        payload["findings"] = [
            {"kind": "missing-test", "summary": f"finding-{index:02d}-" + "x" * 390}
            for index in range(20)
        ]
        print(json.dumps(payload))
    elif mode == "escaped-challenger":
        payload["findings"] = [
            {"kind": "missing-test", "summary": "😀" * 500},
            {"kind": "scope-risk", "summary": "🚀" * 145},
        ]
        print(json.dumps(payload))
    elif mode == "array-prose-challenger":
        print("Result: [" + json.dumps(payload) + "] done")
    elif mode == "nested-duplicate-challenger":
        print(
            '{"verdict":"revise","findings":['
            '{"kind":"missing-test","kind":"scope-risk","summary":"x"}'
            '],"required_decisions":[]}'
        )
    elif mode == "truncated-array-challenger":
        print("[" + json.dumps(payload))
    else:
        print(json.dumps(payload))
elif mode == "revise":
    print(json.dumps({
        "verdict": "revise",
        "findings": [{"kind": "scope-risk", "summary": "Narrow the affected paths"}],
        "required_decisions": [],
    }))
elif mode == "revise-until-updated":
    covered = "Incorporate independent review findings" in prompt
    print(json.dumps({
        "verdict": "accept" if covered else "revise",
        "findings": [] if covered else [{"kind": "scope-risk", "summary": "Narrow the affected paths"}],
        "required_decisions": [],
    }))
elif mode == "revise-twice-until-updated":
    converged = "Resolve follow-up review findings" in prompt
    print(json.dumps({
        "verdict": "accept" if converged else "revise",
        "findings": [] if converged else [{"kind": "scope-risk", "summary": "Resolve the remaining blocker"}],
        "required_decisions": [],
    }))
elif mode == "authentication-failed":
    print("login required", file=sys.stderr)
    raise SystemExit(1)
elif mode == "typed-until-revised":
    revised = "Incorporate independent review findings" in prompt
    print(json.dumps({
        "verdict": "accept" if revised else "needs-human-decision",
        "findings": [], "required_decisions": [],
        "decision_requests": [] if revised else [{"key": "role.schema", "requirement_id": "REQ-5"}],
    }))
elif mode == "typed-human":
    print(json.dumps({
        "verdict": "needs-human-decision",
        "findings": [],
        "required_decisions": [],
        "decision_requests": [{"key": "role.schema", "requirement_id": "REQ-5"}],
    }))
elif mode == "human":
    print(json.dumps({
        "verdict": "needs-human-decision",
        "findings": [{"kind": "scope-risk", "summary": "Authorization was not visible"}],
        "required_decisions": ["Confirm whether this task is authorized"],
    }))
elif mode == "contract-aware":
    covered = "REQUIRED_CONTRACT_BEHAVIOR" in prompt
    print(json.dumps({
        "verdict": "accept" if covered else "revise",
        "findings": [] if covered else [{"kind": "objective-drift", "summary": "Contract behavior was omitted"}],
        "required_decisions": [],
    }))
elif mode == "long-challenger":
    print(json.dumps({
        "verdict": "accept",
        "findings": [{"kind": "missing-test", "summary": "x" * 669}],
        "required_decisions": [],
    }))
elif mode == "duplicate-key-challenger":
    print('{"verdict":"revise","verdict":"accept","findings":[],"required_decisions":[]}')
else:
    print("not json")
'''


def _config(
    script: Path, *, planner_mode: str = "planner", challenger_mode: str = "challenger"
) -> dict:
    planner = shlex.join([sys.executable, str(script), planner_mode])
    challenger = shlex.join([sys.executable, str(script), challenger_mode])
    return {
        "providers": {"planner": planner, "challenger": challenger},
        "authorization": {"unattended_providers": ["planner", "challenger"]},
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "planner",
            "challenger_provider": "challenger",
        },
    }


def _script(tmp_path: Path) -> Path:
    path = tmp_path / "planning_provider.py"
    path.write_text(PROVIDER, encoding="utf-8")
    return path


def test_run_ready_executes_distinct_roles_then_stops_for_human_approval(tmp_path: Path):
    project = _project(tmp_path, ["T-1"], config=_config(_script(tmp_path)))
    before = (project / "README.md").read_text(encoding="utf-8")

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate", result
    assert result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    assert (project / "README.md").read_text(encoding="utf-8") == before
    spec, approval = load_planning_artifacts(project, "T-1")
    challenge = load_planning_challenge(project, "T-1")
    assert approval is None
    assert freeze_planning_spec(spec).digest == challenge["planning_spec_hash"]
    assert challenge["planner_provider"] == "planner"
    assert challenge["challenger_provider"] == "challenger"
    assert freeze_planning_challenge(challenge).digest

    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    receipts = planning_execution_receipts(store, "T-1")
    assert receipts["planner"]["provider_invoked"] is True
    assert receipts["challenger"]["provider_invoked"] is True
    assert receipts["planner"]["execution_verified"] is True
    assert receipts["challenger"]["execution_verified"] is True
    assert receipts["challenger"]["review_protocol_version"] == PLANNING_CHALLENGE_REVIEW_PROTOCOL_VERSION
    assert receipts["planner"]["command_digest"] != receipts["challenger"]["command_digest"]
    assert store.conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type IN (?, ?)",
        (PLANNER_RECEIPT, CHALLENGER_RECEIPT),
    ).fetchone()[0] == 2
    report = task_doctor(store, project, "T-1")
    assert report["planning"]["planner_execution"]["provider"] == "planner"
    assert report["planning"]["challenger_execution"]["provider"] == "challenger"
    assert "Keep the requested behavior bounded" not in json.dumps(report)
    store.close()


def test_new_task_is_bound_before_accountable_approval(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    config = _config(_script(tmp_path), challenger_mode="revise-until-updated")
    config["planning_gate"]["approval_authority"] = {
        "version": 1,
        "authority_id": "project-owner:test",
        "approver_id": "owner:test",
    }
    project = _project(tmp_path, ["T-1"], config=config)

    code, result = _run(project)

    assert code != 0 and result["detail"]["next_action"] == "obtain_planning_approval"
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert store.task_baseline("T-1") == GitWorkspace(project).head()
        assert store.task_contract("T-1") is not None
    finally:
        store.close()

    approved = cli_module.main(
        ["--project", str(project), "approve-planning", "--task", "T-1", "--json"]
    )
    approval = json.loads(capsys.readouterr().out)
    assert approved == 0 and approval["approver_id"] == "owner:test"


def test_approved_executed_artifacts_are_reused_without_another_provider_call(tmp_path: Path):
    project = _project(tmp_path, ["T-1"], config=_config(_script(tmp_path)))
    _run(project)
    spec, _ = load_planning_artifacts(project, "T-1")
    challenge = load_planning_challenge(project, "T-1")
    _, approval_path = planning_artifact_paths(project, "T-1")
    approval_path.write_text(
        json.dumps(
            {
                "approved": True,
                "planning_spec_hash": freeze_planning_spec(spec).digest,
                "planning_challenge_hash": freeze_planning_challenge(challenge).digest,
            }
        ),
        encoding="utf-8",
    )
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    before = store.conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type IN (?, ?)",
        (PLANNER_RECEIPT, CHALLENGER_RECEIPT),
    ).fetchone()[0]
    store.close()

    code, result = _run(project)

    assert code == 0 and result["stop_reason"] == "DONE", result
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    after = store.conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type IN (?, ?)",
        (PLANNER_RECEIPT, CHALLENGER_RECEIPT),
    ).fetchone()[0]
    assert after == before == 2
    store.close()


def test_revise_verdict_gets_two_bounded_revisions_then_blocks_if_findings_remain(
    tmp_path: Path,
) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="revise"),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate", result
    assert result["detail"]["next_action"] == NEXT_REVISE_SPEC
    assert load_planning_challenge(project, "T-1")["verdict"] == "revise"
    spec, _approval = load_planning_artifacts(project, "T-1")
    assert "Incorporate independent review findings" in spec["behavior"]
    assert len(result["detail"]["planning_findings"]) == 1
    assert ".stagemesh/planning/T-1.challenge.json" in result["message"]
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 6
        assert len(list(store.task_audit_events(PLANNING_REVISION_INTENT_EVENT, "T-1"))) == 2
        completed = list(
            store.task_audit_events(PLANNING_REVISION_COMPLETED_EVENT, "T-1")
        )
        assert len(completed) == MAX_AUTOMATIC_PLANNING_REVISIONS
        assert [json.loads(row["payload"])["revision_round"] for row in completed] == [
            1,
            2,
        ]
        before = store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0]
    finally:
        store.close()

    second_code, second = _run(project)

    assert second_code != 0 and second["detail"]["next_action"] == NEXT_REVISE_SPEC
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == before
    finally:
        store.close()


def test_revise_without_human_decisions_is_replanned_and_rechallenged_once(
    tmp_path: Path,
) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="revise-until-updated"),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate", result
    assert result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    spec, _approval = load_planning_artifacts(project, "T-1")
    challenge = load_planning_challenge(project, "T-1")
    assert "Incorporate independent review findings" in spec["behavior"]
    assert challenge["verdict"] == "accept"
    assert challenge["planning_spec_hash"] == freeze_planning_spec(spec).digest
    history = project / ".stagemesh" / "planning" / "history"
    assert len(list(history.glob("T-1.spec.*.json"))) == 1
    assert len(list(history.glob("T-1.challenge.*.json"))) == 1
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 4
        assert len(list(store.task_audit_events(PLANNING_REVISION_COMPLETED_EVENT, "T-1"))) == 1
        from stagemesh.efficiency import provider_calls
        assert [call["purpose"] for call in provider_calls(store, "T-1")] == [
            "planning_planner", "planning_challenger", "planning_planner_revision", "planning_challenger",
        ]
    finally:
        store.close()


def test_follow_up_challenge_converges_after_second_bounded_revision(
    tmp_path: Path,
) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(
            _script(tmp_path), challenger_mode="revise-twice-until-updated"
        ),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate", result
    assert result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    spec, _approval = load_planning_artifacts(project, "T-1")
    challenge = load_planning_challenge(project, "T-1")
    assert "Incorporate independent review findings" in spec["behavior"]
    assert "Resolve follow-up review findings" in spec["behavior"]
    assert challenge["verdict"] == "accept"
    history = project / ".stagemesh" / "planning" / "history"
    assert len(list(history.glob("T-1.spec.*.json"))) == 2
    assert len(list(history.glob("T-1.challenge.*.json"))) == 2
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 6
        completed = list(
            store.task_audit_events(PLANNING_REVISION_COMPLETED_EVENT, "T-1")
        )
        assert len(completed) == MAX_AUTOMATIC_PLANNING_REVISIONS
    finally:
        store.close()


def test_existing_single_revision_state_resumes_after_runtime_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stagemesh import planning_execution

    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="revise"),
    )
    monkeypatch.setattr(planning_execution, "MAX_AUTOMATIC_PLANNING_REVISIONS", 1)

    first_code, first = _run(project)

    assert first_code != 0 and first["detail"]["next_action"] == NEXT_REVISE_SPEC
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert len(
            list(store.task_audit_events(PLANNING_REVISION_COMPLETED_EVENT, "T-1"))
        ) == 1
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 4
    finally:
        store.close()

    monkeypatch.setattr(
        planning_execution,
        "MAX_AUTOMATIC_PLANNING_REVISIONS",
        MAX_AUTOMATIC_PLANNING_REVISIONS,
    )
    second_code, second = _run(project)

    assert second_code != 0 and second["detail"]["next_action"] == NEXT_REVISE_SPEC
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        completed = list(
            store.task_audit_events(PLANNING_REVISION_COMPLETED_EVENT, "T-1")
        )
        assert len(completed) == MAX_AUTOMATIC_PLANNING_REVISIONS
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 6
    finally:
        store.close()


def test_interrupted_planning_revision_restores_both_authoritative_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stagemesh import spec_planning

    project = _project(tmp_path, ["T-1"])
    current_spec = _spec(
        contract_hash=_contract_digest(), baseline_sha=GitWorkspace(project).head()
    )
    current_frozen = freeze_planning_spec(current_spec)
    challenge = {
        "version": 1,
        "planning_spec_hash": current_frozen.digest,
        "planner_provider": "planner",
        "challenger_provider": "challenger",
        "verdict": "revise",
        "findings": [{"kind": "missing-test", "summary": "Add the missing test"}],
        "required_decisions": [],
    }
    spec_path, _approval_path = planning_artifact_paths(project, "T-1")
    challenge_path = spec_path.with_name("T-1.challenge.json")
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(json.dumps(current_spec), encoding="utf-8")
    challenge_path.write_text(json.dumps(challenge), encoding="utf-8")
    revised_spec = {**current_spec, "behavior": ["Revised bounded behavior"]}
    original_replace = spec_planning.os.replace
    replacements = 0

    def interrupt_second_replace(source, destination):
        nonlocal replacements
        replacements += 1
        if replacements == 2:
            raise OSError("simulated artifact transition interruption")
        return original_replace(source, destination)

    monkeypatch.setattr(spec_planning.os, "replace", interrupt_second_replace)
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        store.migrate()
        assert store.upsert_task("task T-1", source_id="T-1") == "T-1"
        with pytest.raises(OSError, match="simulated artifact transition interruption"):
            publish_automatic_planning_revision(
                store,
                project,
                "T-1",
                current_spec_payload=current_spec,
                challenge_payload=challenge,
                revised_spec_payload=revised_spec,
            )
        assert freeze_planning_spec(json.loads(spec_path.read_text(encoding="utf-8"))).digest == current_frozen.digest
        assert freeze_planning_challenge(json.loads(challenge_path.read_text(encoding="utf-8"))).digest == freeze_planning_challenge(challenge).digest
        assert len(list(store.task_audit_events(PLANNING_REVISION_ABORTED_EVENT, "T-1"))) == 1
        assert list(store.task_audit_events(PLANNING_REVISION_COMPLETED_EVENT, "T-1")) == []
    finally:
        store.close()


def test_accountable_gate_surfaces_challenge_decisions_before_missing_approval(tmp_path: Path):
    config = _config(_script(tmp_path), challenger_mode="human")
    config["planning_gate"]["approval_authority"] = {
        "version": 1,
        "authority_id": "project-owner:example",
        "approver_id": "owner:example",
    }
    project = _project(tmp_path, ["T-1"], config=config)

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate"
    assert result["detail"]["next_action"] == "resolve_planning_challenge_decisions"
    assert result["detail"]["required_decisions"] == ["Confirm whether this task is authorized"]
    assert "Confirm whether this task is authorized" in result["message"]
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
        assert list(store.task_audit_events(PLANNING_REVISION_INTENT_EVENT, "T-1")) == []
    finally:
        store.close()


def test_current_protocol_human_decision_cannot_be_rerolled(tmp_path: Path):
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="human"),
    )
    code, result = _run(project)
    assert code != 0 and result["detail"]["next_action"] == "resolve_planning_challenge_decisions"
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        with pytest.raises(PlanningChallengeRefreshRefusal, match="already used the contract-aware review protocol"):
            retire_planning_challenge(store, project, "T-1", reason="try the same review again")
    finally:
        store.close()


def test_challenger_receives_authoritative_task_contract(tmp_path: Path):
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="contract-aware"),
    )
    contract_path = project / ".stagemesh" / "contracts" / "T-1.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["objective"] = "REQUIRED_CONTRACT_BEHAVIOR"
    contract_path.write_text(json.dumps(contract), encoding="utf-8")

    code, result = _run(project)

    assert code != 0 and result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    assert load_planning_challenge(project, "T-1")["verdict"] == "accept"
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert planning_execution_receipts(store, "T-1")["challenger"]["execution_verified"] is True
    finally:
        store.close()


def test_explicit_refresh_preserves_old_decision_then_reruns_current_independent_challenger(tmp_path: Path):
    script = _script(tmp_path)
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(script, challenger_mode="human"),
    )
    contract_path = project / ".stagemesh" / "contracts" / "T-1.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["objective"] = "REQUIRED_CONTRACT_BEHAVIOR"
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    code, result = _run(project)
    assert code != 0 and result["detail"]["next_action"] == "resolve_planning_challenge_decisions"
    old_challenge = load_planning_challenge(project, "T-1")
    old_digest = freeze_planning_challenge(old_challenge).digest

    config_path = project / ".stagemesh" / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["providers"]["challenger"] = shlex.join([sys.executable, str(script), "contract-aware"])
    config_path.write_text(json.dumps(config), encoding="utf-8")
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        rows = store.conn.execute(
            "SELECT rowid, payload FROM audit_events WHERE event_type=?",
            (CHALLENGER_RECEIPT,),
        ).fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            if payload.get("artifact_digest") == old_digest:
                payload.pop("review_protocol_version", None)  # artifact produced before the protocol receipt existed
                store.conn.execute(
                    "UPDATE audit_events SET payload=?, created_at=? WHERE rowid=?",
                    (
                        json.dumps(payload, sort_keys=True),
                        CONTRACT_AWARE_CHALLENGE_CUTOVER_EPOCH - 1,
                        row["rowid"],
                    ),
                )
        store.conn.commit()
        retired = retire_planning_challenge(
            store,
            project,
            "T-1",
            reason="the current challenger now receives the authoritative task contract",
        )
        assert retired["retired_challenge_hash"] == old_digest
        assert json.loads((project / retired["archive_path"]).read_text(encoding="utf-8"))["verdict"] == "needs-human-decision"
        assert len(list(store.task_audit_events(PLANNING_CHALLENGE_RETIRED_EVENT, "T-1"))) == 1
    finally:
        store.close()

    code, result = _run(project)

    assert code != 0 and result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    assert load_planning_challenge(project, "T-1")["verdict"] == "accept"
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        challenger_events = list(store.task_audit_events(CHALLENGER_RECEIPT, "T-1"))
        assert len(challenger_events) == 2
        assert planning_execution_receipts(store, "T-1")["challenger"]["execution_verified"] is True
    finally:
        store.close()


def test_long_provider_finding_is_visibly_bounded_instead_of_refusing_planning(
    tmp_path: Path,
):
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="long-challenger"),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate"
    assert result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    challenge = load_planning_challenge(project, "T-1")
    summary = challenge["findings"][0]["summary"]
    assert len(summary) == 500
    assert summary.endswith("... [truncated by StageMesh]")
    assert freeze_planning_challenge(challenge).digest
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    assert [row["status"] for row in store.conn.execute("SELECT status FROM executions ORDER BY started_at")] == [
        "SUCCEEDED",
        "SUCCEEDED",
    ]
    store.close()


def test_malformed_challenger_output_fails_closed_after_trusted_planner(tmp_path: Path):
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="malformed"),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "challenger_invalid"
    assert load_planning_artifacts(project, "T-1")[0] is not None
    assert load_planning_challenge(project, "T-1") is None
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    statuses = [row["status"] for row in store.conn.execute("SELECT status FROM executions ORDER BY started_at")]
    assert statuses == ["SUCCEEDED", "FAILED", "FAILED"]
    assert store.conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
        (PLANNING_PROTOCOL_RETRY,),
    ).fetchone()[0] == 1
    store.close()


def test_wrapped_provider_objects_complete_both_planning_roles(tmp_path: Path):
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(
            _script(tmp_path),
            planner_mode="wrapped-planner",
            challenger_mode="wrapped-challenger",
        ),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate"
    assert result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    assert load_planning_artifacts(project, "T-1")[0] is not None
    assert load_planning_challenge(project, "T-1")["verdict"] == "accept"


def test_multiple_provider_objects_remain_ambiguous_and_fail_closed(tmp_path: Path):
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="ambiguous-challenger"),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "challenger_invalid"
    assert load_planning_challenge(project, "T-1") is None


@pytest.mark.parametrize("mode", ["aggregate-challenger", "escaped-challenger"])
def test_locally_valid_challenge_is_fitted_to_the_canonical_budget(
    tmp_path: Path, mode: str
) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode=mode),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate"
    assert result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    challenge = load_planning_challenge(project, "T-1")
    frozen = freeze_planning_challenge(challenge)
    assert len(frozen.canonical_json) <= 8_000
    assert len(challenge["findings"]) == (20 if mode == "aggregate-challenger" else 2)
    assert all(item["summary"] for item in challenge["findings"])
    assert any(item["summary"].endswith("... [truncated by StageMesh]") for item in challenge["findings"])


def test_locally_valid_planner_output_is_fitted_to_the_canonical_budget(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), planner_mode="aggregate-planner"),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate"
    assert result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    spec, _ = load_planning_artifacts(project, "T-1")
    frozen = freeze_planning_spec(spec)
    assert len(frozen.canonical_json) <= 8_000
    assert len(spec["behavior"]) == len(spec["non_goals"]) == len(spec["acceptance_checks"]) == 20
    assert any(item.endswith("... [truncated by StageMesh]") for item in spec["behavior"])


def test_invalid_revision_spec_refs_receive_one_bounded_protocol_correction(
    tmp_path: Path,
) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(
            _script(tmp_path),
            planner_mode="invalid-revision-spec-refs",
            challenger_mode="revise-until-updated",
        ),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate"
    assert result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    spec, _ = load_planning_artifacts(project, "T-1")
    assert spec["spec_refs"] == ["README.md"]
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        statuses = [
            row["status"]
            for row in store.conn.execute("SELECT status FROM executions ORDER BY started_at")
        ]
        assert statuses == ["SUCCEEDED", "SUCCEEDED", "FAILED", "SUCCEEDED", "SUCCEEDED"]
        assert store.conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
            (PLANNING_PROTOCOL_RETRY,),
        ).fetchone()[0] == 1
    finally:
        store.close()


def test_persistently_invalid_spec_refs_stop_after_one_correction(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), planner_mode="always-invalid-spec-refs"),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "planner_invalid"
    assert load_planning_artifacts(project, "T-1")[0] is None
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        statuses = [
            row["status"]
            for row in store.conn.execute("SELECT status FROM executions ORDER BY started_at")
        ]
        assert statuses == ["FAILED", "FAILED"]
        assert store.conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
            (PLANNING_PROTOCOL_RETRY,),
        ).fetchone()[0] == 1
    finally:
        store.close()


def test_invalid_challenger_kinds_receive_one_bounded_protocol_correction(
    tmp_path: Path,
) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="invalid-kind-once"),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_gate"
    assert result["detail"]["next_action"] == NEXT_APPROVE_SPEC
    challenge = load_planning_challenge(project, "T-1")
    assert challenge["findings"] == [
        {"kind": "missing-test", "summary": "Inspect README explicitly"}
    ]
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        statuses = [
            row["status"]
            for row in store.conn.execute("SELECT status FROM executions ORDER BY started_at")
        ]
        assert statuses == ["SUCCEEDED", "FAILED", "SUCCEEDED"]
        event = store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type=?",
            (PLANNING_PROTOCOL_RETRY,),
        ).fetchone()
        assert json.loads(event["payload"])["protocol_role"] == "challenger"
    finally:
        store.close()


def test_persistently_invalid_challenger_kind_stops_after_one_correction(
    tmp_path: Path,
) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="always-invalid-kind"),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "challenger_invalid"
    assert load_planning_artifacts(project, "T-1")[0] is not None
    assert load_planning_challenge(project, "T-1") is None
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        statuses = [
            row["status"]
            for row in store.conn.execute("SELECT status FROM executions ORDER BY started_at")
        ]
        assert statuses == ["SUCCEEDED", "FAILED", "FAILED"]
        assert store.conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
            (PLANNING_PROTOCOL_RETRY,),
        ).fetchone()[0] == 1
    finally:
        store.close()


def test_duplicate_provider_json_keys_fail_closed(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode="duplicate-key-challenger"),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "challenger_invalid"
    assert load_planning_challenge(project, "T-1") is None


@pytest.mark.parametrize(
    "mode",
    [
        "array-prose-challenger",
        "nested-duplicate-challenger",
        "truncated-array-challenger",
    ],
)
def test_ambiguous_json_wrappers_and_nested_duplicate_keys_fail_closed(
    tmp_path: Path, mode: str
) -> None:
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), challenger_mode=mode),
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "challenger_invalid"
    assert load_planning_challenge(project, "T-1") is None


def test_validation_text_cannot_spoof_an_over_budget_error_code() -> None:
    payload = {
        "behavior": ["bounded"],
        "non_goals": [],
        "affected_paths": ["README.md"],
        "acceptance_checks": ["inspect"],
        "decisions": [{"question": "cannot fit", "resolution": ""}],
        "spec_refs": [],
    }

    with pytest.raises(PlanningExecutionError) as exc:
        _freeze_planner(payload, "a" * 64, "b" * 40)

    assert exc.value.code == "planner_invalid"


def test_new_planning_artifact_is_published_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stagemesh import planning_execution

    target = tmp_path / "planning.json"

    def interrupt_publish(*_args, **_kwargs):
        raise OSError("simulated publication interruption")

    operation = "rename" if os.name == "nt" else "link"
    monkeypatch.setattr(planning_execution.os, operation, interrupt_publish)

    with pytest.raises(PlanningExecutionError) as exc:
        planning_execution._write_new(target, '{"valid":true}')

    assert exc.value.code == "planning_artifact_publish_failed"
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_planning_artifact_publication_keeps_the_winner(tmp_path: Path) -> None:
    from stagemesh.planning_execution import _write_new_bytes

    target = tmp_path / "planning.json"
    original = b'{"winner":true}\n'
    _write_new_bytes(target, original)

    with pytest.raises(PlanningExecutionError) as exc:
        _write_new_bytes(target, b'{"winner":false}\n')

    assert exc.value.code == "planning_artifact_race"
    assert target.read_bytes() == original
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.skipif(os.name != "nt", reason="Windows publishes a planning artifact by exclusive rename")
def test_windows_planning_artifact_creation_needs_no_hardlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stagemesh.planning_execution import _write_new_bytes

    def refused_link(*_args, **_kwargs):
        raise PermissionError("hardlinks unavailable")

    monkeypatch.setattr(os, "link", refused_link)
    target = tmp_path / "planning.json"
    payload = b'{"frozen":true}\n'
    _write_new_bytes(target, payload)
    assert target.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [target]


def test_missing_artifact_after_receipt_is_recoverable_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stagemesh import planning_execution

    project = _project(tmp_path, ["T-1"], config=_config(_script(tmp_path)))
    write_new = planning_execution._write_new
    attempts = 0

    def interrupt_once(path, text):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PlanningExecutionError(
                "planning_artifact_publish_failed", "simulated publication interruption"
            )
        return write_new(path, text)

    monkeypatch.setattr(planning_execution, "_write_new", interrupt_once)

    first_code, first = _run(project)
    second_code, second = _run(project)

    assert first_code != 0
    assert first["detail"]["next_action"] == "planning_artifact_publish_failed"
    assert second_code != 0 and second["stop_reason"] == "REFUSED:planning_gate"
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        planner_receipts = store.conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?", (PLANNER_RECEIPT,)
        ).fetchone()[0]
        challenger_receipts = store.conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?", (CHALLENGER_RECEIPT,)
        ).fetchone()[0]
    finally:
        store.close()
    assert (planner_receipts, challenger_receipts) == (2, 1)


def test_execution_receipt_is_durable_before_each_artifact_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stagemesh import planning_execution

    project = _project(tmp_path, ["T-1"], config=_config(_script(tmp_path)))
    events: list[str] = []
    record_receipt = planning_execution._record_receipt
    write_new = planning_execution._write_new

    def observe_receipt(*args, **kwargs):
        events.append(f"receipt:{args[1]}")
        return record_receipt(*args, **kwargs)

    def observe_write(path, text):
        events.append(f"write:{path.name}")
        return write_new(path, text)

    monkeypatch.setattr(planning_execution, "_record_receipt", observe_receipt)
    monkeypatch.setattr(planning_execution, "_write_new", observe_write)

    _run(project)

    assert events == [
        f"receipt:{PLANNER_RECEIPT}",
        "write:T-1.spec.json",
        f"receipt:{CHALLENGER_RECEIPT}",
        "write:T-1.challenge.json",
    ]


def test_distinct_names_with_the_same_command_are_not_independent(tmp_path: Path):
    script = _script(tmp_path)
    config = _config(script)
    config["providers"]["challenger"] = config["providers"]["planner"]
    project = _project(tmp_path, ["T-1"], config=config)

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "planning_roles_not_independent"
    assert load_planning_artifacts(project, "T-1")[0] is None
    assert load_planning_challenge(project, "T-1") is None


@pytest.mark.parametrize("aliased", [False, True])
def test_fresh_planning_rejects_unusable_challenger_before_provider_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aliased: bool,
) -> None:
    config = _config(_script(tmp_path))
    config["providers"]["challenger"] = (
        config["providers"]["planner"] if aliased
        else {"command": config["providers"]["challenger"], "capabilities": ["IMPLEMENT"]}
    )
    project = _project(tmp_path, ["T-1"], config=config)

    def unexpected_provider(*args, **kwargs):
        pytest.fail("fresh planner started while its required challenger was unusable")

    monkeypatch.setattr("stagemesh.planning_execution._run_role", unexpected_provider)
    code, result = _run(project)
    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    expected = "planning_roles_not_independent" if aliased else "planning_provider_unavailable"
    assert result["detail"]["next_action"] == expected


def test_explicit_provider_authorization_refusal_happens_before_launch(tmp_path: Path):
    config = _config(_script(tmp_path))
    config["authorization"]["unattended_providers"] = ["challenger"]
    project = _project(tmp_path, ["T-1"], config=config)

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "provider_not_authorized"
    assert load_planning_artifacts(project, "T-1")[0] is None
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
    store.close()


def test_planner_source_mutation_is_rejected_and_never_reaches_the_project(tmp_path: Path):
    project = _project(
        tmp_path,
        ["T-1"],
        config=_config(_script(tmp_path), planner_mode="mutate"),
    )
    before = (project / "README.md").read_text(encoding="utf-8")

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "planner_mutated_source"
    assert (project / "README.md").read_text(encoding="utf-8") == before
    assert load_planning_artifacts(project, "T-1")[0] is None
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    assert [row["status"] for row in store.conn.execute("SELECT status FROM executions")] == [
        "FAILED"
    ]
    store.close()


def test_configured_planner_does_not_treat_a_manual_provider_name_as_execution_proof(
    tmp_path: Path,
):
    project = _project(tmp_path, ["T-1"], config=_config(_script(tmp_path)))
    spec = _spec(
        contract_hash=_contract_digest(), baseline_sha=GitWorkspace(project).head()
    )
    spec_path, _ = planning_artifact_paths(project, "T-1")
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(json.dumps(spec), encoding="utf-8")

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "planner_execution_unverified"
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
    store.close()


def test_provider_command_drift_invalidates_prior_execution_receipt(tmp_path: Path):
    script = _script(tmp_path)
    config = _config(script)
    project = _project(tmp_path, ["T-1"], config=config)
    _run(project)
    config["providers"]["planner"] = shlex.join(
        [sys.executable, str(script), "planner", "changed-command-identity"]
    )
    (project / ".stagemesh" / "config.json").write_text(
        json.dumps(config), encoding="utf-8"
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "planner_execution_unverified"
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
    store.close()


def test_accountably_approved_plan_survives_later_provider_command_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _script(tmp_path)
    config = _config(script)
    config["planning_gate"]["approval_authority"] = {
        "version": 1,
        "authority_id": "project-owner:test",
        "approver_id": "owner:test",
    }
    project = _project(tmp_path, ["T-1"], config=config)
    code, result = _run(project)
    assert code != 0 and result["detail"]["next_action"] == "obtain_planning_approval", result
    assert cli_module.main(
        ["--project", str(project), "approve-planning", "--task", "T-1", "--json"]
    ) == 0
    capsys.readouterr()

    config["providers"]["planner"] = shlex.join(
        [sys.executable, str(script), "planner", "changed-command-identity"]
    )
    (project / ".stagemesh" / "config.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    before = store.conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type IN (?, ?)",
        (PLANNER_RECEIPT, CHALLENGER_RECEIPT),
    ).fetchone()[0]
    store.close()

    code, result = _run(project)

    assert code == 0 and result["stop_reason"] == "DONE", result
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    after = store.conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event_type IN (?, ?)",
        (PLANNER_RECEIPT, CHALLENGER_RECEIPT),
    ).fetchone()[0]
    assert after == before == 2
    store.close()


def test_stale_accountable_approval_does_not_bypass_provider_command_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _script(tmp_path)
    config = _config(script)
    config["planning_gate"]["approval_authority"] = {
        "version": 1,
        "authority_id": "project-owner:test",
        "approver_id": "owner:test",
    }
    project = _project(tmp_path, ["T-1"], config=config)
    _run(project)
    assert cli_module.main(
        ["--project", str(project), "approve-planning", "--task", "T-1", "--json"]
    ) == 0
    capsys.readouterr()

    spec_path, _approval_path = planning_artifact_paths(project, "T-1")
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["behavior"].append("unapproved artifact mutation")
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    config["providers"]["planner"] = shlex.join(
        [sys.executable, str(script), "planner", "changed-command-identity"]
    )
    (project / ".stagemesh" / "config.json").write_text(
        json.dumps(config), encoding="utf-8"
    )

    code, result = _run(project)

    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution"
    assert result["detail"]["next_action"] == "planner_execution_unverified"


def test_config_rejects_untrusted_or_same_provider_role_combinations(tmp_path: Path):
    runtime = tmp_path / ".stagemesh"
    runtime.mkdir()
    config_path = runtime / "config.json"
    cases = [
        {
            "providers": {"one": "one"},
            "planning_gate": {
                "require_approved_spec": True,
                "require_plan_challenge": True,
                "challenger_provider": "one",
            },
        },
        {
            "providers": {"one": "one"},
            "planning_gate": {
                "require_approved_spec": True,
                "require_plan_challenge": True,
                "planner_provider": "one",
                "challenger_provider": "one",
            },
        },
        {
            "planning_gate": {
                "require_approved_spec": True,
                "planner_provider": "unknown",
            },
        },
        {
            "planning_gate": {
                "require_approved_spec": True,
                "planner_provider": True,
            },
        },
    ]
    for payload in cases:
        config_path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ConfigValidationError):
            load_config(tmp_path)


def _governed_config(script: Path, *, challenger_mode: str = "challenger") -> dict:
    settings = _config(script, challenger_mode=challenger_mode)
    settings['github'] = {'owner': 'fixture', 'repo': 'planning'}
    settings["governance_profile"] = "governed-sdd"
    settings["merging"] = {"mode": "pr_only"}
    settings["routing"] = {"require_independent_review": True}
    settings["providers"]["fallback"] = shlex.join([sys.executable, str(script), "contract-aware"])
    settings["authorization"]["unattended_providers"].append("fallback")
    settings["planning_gate"]["approval_authority"] = {
        "version": 1,
        "authority_id": "project-owner:test",
        "approver_id": "owner:test",
    }
    return settings


def test_governed_challenger_publishes_typed_requests_with_protocol_three(tmp_path: Path):
    project = _project(tmp_path, ["T-1"], config=_governed_config(_script(tmp_path), challenger_mode="typed-human"))
    _, result = _run(project)
    assert result["stop_reason"] == "REFUSED:planning_gate"
    challenge = load_planning_challenge(project, "T-1")
    assert challenge["version"] == 2
    assert challenge["decision_requests"] == [{"key": "role.schema", "requirement_id": "REQ-5"}]
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        receipt = planning_execution_receipts(store, "T-1")["challenger"]
        assert receipt["review_protocol_version"] == 3
        assert receipt["execution_verified"] is True
    finally:
        store.close()


def test_governed_planning_recovers_advanced_baseline_and_ineligible_preference(tmp_path: Path):
    script = _script(tmp_path)
    settings = _governed_config(script)
    project = _project(tmp_path, ["T-1"], config=settings)
    _, initial = _run(project)
    assert initial["detail"]["next_action"] == "obtain_planning_approval", initial

    old_spec, old_approval = load_planning_artifacts(project, "T-1")
    old_challenge = load_planning_challenge(project, "T-1")
    assert old_approval is None
    assert old_challenge["challenger_provider"] == "challenger"

    git = GitWorkspace(project)
    (project / "README.md").write_text("new main\n", encoding="utf-8")
    git.run("add", "README.md")
    git.run("commit", "-m", "advance main")
    baseline = git.head()
    settings["providers"]["challenger"] = {
        "command": settings["providers"]["challenger"],
        "capabilities": ["IMPLEMENT"],
    }
    settings["providers"]["fallback"] = shlex.join([sys.executable, str(script), "challenger", "fallback"])
    (project / ".stagemesh" / "config.json").write_text(json.dumps(settings), encoding="utf-8")

    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")

    def advance(task_id: str) -> dict:
        store.rebaseline_task(task_id, baseline)
        return {}

    def run_child(task_id: str, _max_steps: int) -> RunResult:
        code, result = _run(project, "--task", task_id)
        return RunResult(result["stop_reason"], result["message"], code)

    try:
        report = run_window(
            store, project, load_config(project),
            WindowOptions(tasks=["T-1"], max_tasks=1, open_prs=False, integration_mode=INTEGRATION_LOCAL),
            WaveHooks(run_child, advance, target_sha=lambda: baseline, is_ancestor=lambda _old, _new: True),
            base_ref="refs/heads/main", runtime=RuntimeFreshness(running_from="source"),
            list_prs=lambda _project: [],
        )
    finally:
        store.close()
    assert report.tasks[0].baseline_advanced
    assert report.tasks[0].stop_reason == "REFUSED:approval_missing", report.tasks[0].reason
    assert "approve-planning --task T-1" in report.next_command
    spec, approval = load_planning_artifacts(project, "T-1")
    challenge = load_planning_challenge(project, "T-1")
    assert approval is None and spec["baseline_sha"] == baseline
    assert challenge["challenger_provider"] == "fallback"
    assert challenge["planner_provider"] == "planner"
    history = project / ".stagemesh" / "planning" / "history"
    archived = [json.loads(path.read_text(encoding="utf-8")) for path in history.glob("*.stale.json")]
    assert old_spec in archived and old_challenge in archived
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert store.conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
        assert len(list(store.task_audit_events(PLANNER_RECEIPT, "T-1"))) == 2
        assert len(list(store.task_audit_events(CHALLENGER_RECEIPT, "T-1"))) == 2
    finally:
        store.close()


def test_governed_challenge_falls_back_after_an_authentication_failure(tmp_path: Path):
    script = _script(tmp_path)
    settings = _governed_config(script, challenger_mode="authentication-failed")
    settings["providers"]["fallback"] = shlex.join([sys.executable, str(script), "challenger"])
    project = _project(tmp_path, ["T-1"], config=settings)

    _, result = _run(project)

    assert result["detail"]["next_action"] == "obtain_planning_approval", result
    challenge = load_planning_challenge(project, "T-1")
    assert challenge["challenger_provider"] == "fallback"
    assert challenge["planner_provider"] == "planner"
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert len(list(store.task_audit_events("planning.provider_fallback", "T-1"))) == 1
        assert store.conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize("available_pair_after_failure", [False, True])
def test_governed_planner_fallback_preserves_independent_pair(
    tmp_path: Path, available_pair_after_failure: bool,
) -> None:
    script = _script(tmp_path)
    settings = _governed_config(script, challenger_mode="planner")
    settings["providers"]["planner"] = shlex.join([sys.executable, str(script), "authentication-failed"])
    if available_pair_after_failure:
        settings["providers"]["fallback"] = shlex.join([sys.executable, str(script), "challenger"])
    else:
        del settings["providers"]["fallback"]
        settings["authorization"]["unattended_providers"].remove("fallback")
    project = _project(tmp_path, ["T-1"], config=settings)

    _, result = _run(project)

    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        actors = [row[0] for row in store.conn.execute("SELECT actor FROM executions ORDER BY rowid")]
        if available_pair_after_failure:
            assert result["detail"]["next_action"] == "obtain_planning_approval", result
            assert actors == ["planner", "challenger", "fallback"]
            challenge = load_planning_challenge(project, "T-1")
            assert challenge["planner_provider"] == "challenger"
            assert challenge["challenger_provider"] == "fallback"
        else:
            assert result["detail"]["next_action"] == "planning_roles_unavailable", result
            assert actors == ["planner"]
            assert load_planning_artifacts(project, "T-1")[0] is None
    finally:
        store.close()


def test_governed_window_preview_uses_retained_staging_baseline(tmp_path: Path) -> None:
    script = _script(tmp_path)
    settings = _governed_config(script)
    project = _project(tmp_path, ["T-1"], config=settings)
    _, initial = _run(project)
    assert initial["detail"]["next_action"] == "obtain_planning_approval", initial

    git = GitWorkspace(project)
    main = git.head()
    branch = git.run("symbolic-ref", "--short", "HEAD").stdout.strip()
    git.run("checkout", "--detach", main)
    (project / "README.md").write_text("staged work\n", encoding="utf-8")
    git.run("add", "README.md")
    git.run("commit", "-m", "stage unrelated work")
    staging = git.head()
    git.run("update-ref", STAGING_REF, staging)
    git.run("switch", branch)

    for provider in ("challenger", "fallback"):
        settings["providers"][provider] = {
            "command": settings["providers"][provider], "capabilities": ["IMPLEMENT"],
        }
    (project / ".stagemesh" / "config.json").write_text(json.dumps(settings), encoding="utf-8")
    config = load_config(project)

    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        local, _ = planned_selection(
            store, WindowOptions(tasks=["T-1"], integration_mode=INTEGRATION_LOCAL), project, config=config, base_ref=branch,
        )
        picked, skipped = planned_selection(
            store, WindowOptions(tasks=["T-1"]), project, config=config, base_ref=branch,
        )
        assert local == ["T-1"] and picked == []
        assert "independent REVIEW providers" in skipped["T-1"]
        assert store.task_baseline("T-1") == main
        assert git.run("rev-parse", STAGING_REF).stdout.strip() == staging
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
    finally:
        store.close()

def _historical_governed_challenge(tmp_path, monkeypatch, *, preledger=False):
    from stagemesh import planning_execution
    project = _project(
        tmp_path, ["T-1"], config=_governed_config(_script(tmp_path), challenger_mode="human")
    )
    current_freeze = planning_execution._freeze_challenge
    def historical_freeze(*args, **kwargs):
        kwargs["typed_requests"] = False
        return current_freeze(*args, **kwargs)
    with monkeypatch.context() as historical:
        historical.setattr(planning_execution, "_freeze_challenge", historical_freeze)
        if preledger:
            # Execute the original runtime path and serializer, with real synthetic subprocesses.
            historical.setattr(planning_execution.provider_planning_operations, "current_planning_inputs",
                               lambda *args, **kwargs: None)
        _, result = _run(project)
    assert result["stop_reason"] == "REFUSED:planning_gate", result
    original = load_planning_challenge(project, "T-1")
    assert original["version"] == 1
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        receipt = planning_execution_receipts(store, "T-1")["challenger"]
        assert receipt["review_protocol_version"] == 2 and receipt["execution_verified"]
    finally:
        store.close()
    return project, original, receipt


@pytest.mark.parametrize("preledger", [False, True])
def test_governed_historical_protocol_two_migrates_once_after_reopen(tmp_path, monkeypatch, preledger):
    from stagemesh.provider_planning_operations import AUTH_EVENT
    project, original, old_receipt = _historical_governed_challenge(tmp_path, monkeypatch, preledger=preledger)
    for _ in range(2):
        _, result = _run(project)
        assert result["stop_reason"] == "REFUSED:planning_gate", result
    migrated = load_planning_challenge(project, "T-1")
    assert migrated["version"] == 2
    assert migrated["required_decisions"] == original["required_decisions"]
    assert migrated["decision_requests"] == []
    history = project / ".stagemesh" / "planning" / "history"
    assert any(json.loads(path.read_text(encoding="utf-8")) == original for path in history.glob("*.json"))
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        receipts = [json.loads(row["payload"]) for row in store.task_audit_events(CHALLENGER_RECEIPT, "T-1")]
        assert len(receipts) == 2
        assert receipts[0]["execution_id"] == old_receipt["execution_id"]
        assert receipts[1]["execution_id"] != old_receipt["execution_id"]
        assert receipts[1]["review_protocol_version"] == 3
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 3
        authorities = [json.loads(row["payload"]) for row in store.task_audit_events(AUTH_EVENT, "T-1")]
        assert [row["reason"] for row in authorities] == ["MIGRATE_PROTOCOL3"]
        from stagemesh.efficiency import provider_calls
        assert [call["purpose"] for call in provider_calls(store, "T-1")] == [
            "planning_planner", "planning_challenger", "planning_challenger_migration",
        ]
    finally:
        store.close()

@pytest.mark.parametrize("preledger", [False, True])
def test_protocol_migration_publication_cut_reuses_completed_execution(tmp_path, monkeypatch, preledger):
    from stagemesh import planning_execution
    project, original, _ = _historical_governed_challenge(tmp_path, monkeypatch, preledger=preledger)
    with monkeypatch.context() as interrupted:
        def cut(*args):
            raise OSError("migration publication cut")
        interrupted.setattr(planning_execution, "_publish_migrated_challenge", cut)
        try:
            _run(project)
        except OSError as exc:
            assert str(exc) == "migration publication cut"
    assert load_planning_challenge(project, "T-1") == original
    def unavailable(*args, **kwargs):
        raise AssertionError("completed migration must replay before provider selection")
    monkeypatch.setattr(planning_execution, "_planning_candidates", unavailable)
    _, result = _run(project)
    assert result["stop_reason"] == "REFUSED:planning_gate", result
    assert load_planning_challenge(project, "T-1")["version"] == 2
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 3
    finally:
        store.close()


@pytest.fixture
def migration_ledger(tmp_path):
    from dataclasses import replace

    from stagemesh.provider_operations import OperationInputs, reserve_attempt
    from stagemesh.provider_planning_operations import publish_planning_success
    from stagemesh.review_identity import command_snapshot
    plan = {
        "behavior": ["Bounded work"], "non_goals": [], "affected_paths": ["README.md"],
        "acceptance_checks": ["Inspect candidate"], "decisions": [], "spec_refs": [],
        "contract_hash": "b" * 64, "baseline_sha": "a" * 40,
    }
    base = OperationInputs("T-1", "fixture/planning", "a" * 40, "b" * 64, None,
                           "PLANNER", "a" * 40, None, None, None)
    store = Store(tmp_path / "migration.db")
    store.migrate()
    store.upsert_task("task", source="github", source_id="T-1")
    try:
        planner = reserve_attempt(store, base, claim_id=None,
                                  command=command_snapshot("planner", ["planner"]))
        publish_planning_success(store, planner, plan)
        challenge_inputs = replace(base, role="CHALLENGER", plan_digest=freeze_planning_spec(plan).digest)
        original = {
            "version": 1, "planning_spec_hash": challenge_inputs.plan_digest,
            "planner_provider": "planner", "challenger_provider": "challenger",
            "verdict": "needs-human-decision", "findings": [], "required_decisions": ["Which schema?"],
        }
        historical = reserve_attempt(store, challenge_inputs, claim_id=None,
                                     command=command_snapshot("challenger", ["challenger"]))
        publish_planning_success(store, historical, original)
        migration_inputs = replace(challenge_inputs, challenge_digest=freeze_planning_challenge(original).digest)
        yield store, migration_inputs, original
    finally:
        store.close()


def test_protocol_migration_ledger_reserves_once_and_replays(migration_ledger):
    from stagemesh.provider_operations import OperationRefusal, reserve_attempt
    from stagemesh.provider_planning_operations import (
        completed_planning_result,
        planning_authorizations,
        publish_planning_success,
    )
    from stagemesh.review_identity import command_snapshot
    store, migration_inputs, original = migration_ledger
    migrated = reserve_attempt(store, migration_inputs, claim_id=None,
                               command=command_snapshot("challenger", ["challenger"]))
    replacement = {**original, "version": 2, "decision_requests": []}
    publish_planning_success(store, migrated, replacement)
    reopened = Store(store.db_path)
    try:
        assert completed_planning_result(reopened, migration_inputs).payload == replacement
        assert len(planning_authorizations(reopened)) == 1
        with pytest.raises(OperationRefusal, match="operation_completed"):
            reserve_attempt(reopened, migration_inputs, claim_id=None,
                            command=command_snapshot("fallback", ["fallback"]))
        assert reopened.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 3
    finally:
        reopened.close()


@pytest.mark.parametrize("field", ["plan_digest", "challenge_digest", "contract_digest", "workload_digest"])
def test_protocol_migration_ledger_rejects_changed_authority(migration_ledger, field):
    from dataclasses import replace

    from stagemesh.provider_operations import OperationRefusal, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    store, inputs, _ = migration_ledger
    with pytest.raises(OperationRefusal):
        reserve_attempt(store, replace(inputs, **{field: "f" * 64}), claim_id=None,
                        command=command_snapshot("challenger", ["challenger"]))
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2


@pytest.mark.parametrize("outcome", ["unknown", "failed"])
def test_protocol_migration_ledger_preserves_unknown_and_two_start_budget(migration_ledger, outcome):
    from stagemesh.domain import ExecutionStatus
    from stagemesh.provider_operations import OperationRefusal, finish_attempt, reserve_attempt
    from stagemesh.provider_planning_operations import planning_authorizations
    from stagemesh.review_identity import command_snapshot
    store, inputs, _ = migration_ledger
    first = reserve_attempt(store, inputs, claim_id=None,
                            command=command_snapshot("challenger", ["challenger"]))
    if outcome == "failed":
        finish_attempt(store, first, ExecutionStatus.FAILED, result="synthetic failure")
        second = reserve_attempt(store, inputs, claim_id=None,
                                 command=command_snapshot("fallback", ["fallback"]))
        finish_attempt(store, second, ExecutionStatus.FAILED, result="second failure")
    reopened = Store(store.db_path)
    try:
        with pytest.raises(OperationRefusal, match="operation_unknown" if outcome == "unknown" else "operation_exhausted"):
            reserve_attempt(reopened, inputs, claim_id=None,
                            command=command_snapshot("third", ["third"]))
        assert len(planning_authorizations(reopened)) == 1
        assert reopened.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == (3 if outcome == "unknown" else 4)
    finally:
        reopened.close()


@pytest.mark.parametrize("cut", [False, True])
def test_protocol_migration_publication_reuses_exact_archive(tmp_path, monkeypatch, cut):
    from stagemesh import planning_execution
    original = freeze_planning_challenge({
        "version": 1, "planning_spec_hash": "a" * 64,
        "planner_provider": "planner", "challenger_provider": "challenger",
        "verdict": "needs-human-decision", "findings": [], "required_decisions": ["Which schema?"],
    })
    migrated = freeze_planning_challenge({
        **json.loads(original.canonical_json), "version": 2, "decision_requests": [],
    })
    path = planning_execution.planning_challenge_path(tmp_path, "T-1")
    path.parent.mkdir(parents=True)
    original_bytes = (original.canonical_json + "\n").encode()
    path.write_bytes(original_bytes)
    archive = path.parent / "history" / f"{path.stem}.{original.digest}.protocol2.json"
    archive.parent.mkdir()
    archive.write_bytes(original_bytes)
    if cut:
        with monkeypatch.context() as interrupted:
            def fail_replace(*args):
                raise OSError("atomic replace cut")
            interrupted.setattr(planning_execution.os, "replace", fail_replace)
            with pytest.raises(OSError, match="atomic replace cut"):
                planning_execution._publish_migrated_challenge(tmp_path, "T-1", original, migrated)
        assert path.read_bytes() == original_bytes
        assert archive.read_bytes() == original_bytes
    planning_execution._publish_migrated_challenge(tmp_path, "T-1", original, migrated)
    assert freeze_planning_challenge(load_planning_challenge(tmp_path, "T-1")).digest == migrated.digest
    assert archive.read_bytes() == original_bytes


@pytest.mark.parametrize("linked", ["active", "archive"])
def test_protocol_migration_publication_refuses_reported_symlink(tmp_path, monkeypatch, linked):
    from stagemesh import planning_execution
    original = freeze_planning_challenge({
        "version": 1, "planning_spec_hash": "a" * 64,
        "planner_provider": "planner", "challenger_provider": "challenger",
        "verdict": "needs-human-decision", "findings": [], "required_decisions": ["Which schema?"],
    })
    migrated = freeze_planning_challenge({
        **json.loads(original.canonical_json), "version": 2, "decision_requests": [],
    })
    path = planning_execution.planning_challenge_path(tmp_path, "T-1")
    path.parent.mkdir(parents=True)
    path.write_text(original.canonical_json, encoding="utf-8")
    archive = path.parent / "history" / f"{path.stem}.{original.digest}.protocol2.json"
    target = path if linked == "active" else archive
    original_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == target or original_is_symlink(self))
    with pytest.raises(PlanningExecutionError, match="invalid migration artifact path"):
        planning_execution._publish_migrated_challenge(tmp_path, "T-1", original, migrated)
    assert path.read_text(encoding="utf-8") == original.canonical_json


@pytest.mark.parametrize("repeats", [False, True])
def test_configured_answered_request_completes_bounded_planning_lifecycle(tmp_path, monkeypatch, repeats):
    from test_approved_decisions import document
    from test_run_ready import _register_workload_task
    from test_workload_preflight import _full_fixture

    from stagemesh import provider_planning_operations as operations
    from stagemesh.workload_preflight import (
        freeze_workload_selection,
        preflight_workload,
        workload_identity,
    )
    approved = document("string", "caller-supplied schema")
    for section in ("schemas", "facts"):
        approved[section][0]["applies_to"] = {"change_ids": ["change-01"], "task_types": ["python-api"]}
    commit_all = GitWorkspace.commit_all
    def commit_with_approved_fact(workspace, message, *args, **kwargs):
        if message == "fixture base":
            (workspace.path / "decisions.json").write_text(json.dumps(approved), encoding="utf-8")
        return commit_all(workspace, message, *args, **kwargs)
    with monkeypatch.context() as creation:
        creation.setattr(GitWorkspace, "commit_all", commit_with_approved_fact)
        fixture = _full_fixture(tmp_path)
    try:
        project, store, task = fixture.project, fixture.store, "task-1"
        # This lifecycle needs one real frozen direct change, not the inventory stress case.
        fixture.snapshot["changes"] = [row for row in fixture.snapshot["changes"] if row["id"] == "change-01"]
        fixture.snapshot["children"] = []
        fixture.snapshot["expected"] = dict.fromkeys(fixture.snapshot["expected"], 0) | {
            "active_changes": 1, "direct": 1, "scenarios": 5, "task_types": 1,
        }
        fixture.write()
        _register_workload_task(store, task, "1001")
        contract_path = project / ".stagemesh" / "contracts" / f"{task}.json"
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        contract["spec_refs"] = ["decisions.json"]
        contract_path.write_text(json.dumps(contract), encoding="utf-8")
        script = _script(tmp_path)
        script.write_text(PROVIDER.replace('"affected_paths": ["README.md"]',
                                          '"affected_paths": ' + json.dumps(contract["allowed_files"])),
                          encoding="utf-8")
        config = _governed_config(script, challenger_mode="typed-human" if repeats else "typed-until-revised")
        (project / ".stagemesh" / "config.json").write_text(json.dumps(config), encoding="utf-8")
        selected = workload_identity(preflight_workload(project, store), task)
        freeze_workload_selection(project, store, task, selected)
        store.close()
        _, result = _run(project)
        store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
        expected = "planning_decision_allowance_exhausted" if repeats else "obtain_planning_approval"
        assert result["detail"]["next_action"] == expected, result
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 4
        assert [row["reason"] for row in operations.planning_authorizations(store)] == ["ANSWERED_REVISION", "RECHALLENGE"]
        for _ in range(2):
            _, result = _run(project)
            assert result["detail"]["next_action"] == expected, result
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 4
    finally:
        store.close()
        fixture.store.close()


@pytest.fixture
def preledger_migration(tmp_path, request):
    from stagemesh.domain import ExecutionKind, ExecutionStatus
    from stagemesh.planning_execution import _record_receipt
    from stagemesh.provider_operations import OperationInputs, _digest
    from stagemesh.review_identity import command_snapshot
    store = Store(tmp_path / "legacy.db")
    store.migrate()
    store.upsert_task("task", source="github", source_id="T-1")
    plan = {"behavior": ["Bounded"], "affected_paths": ["README.md"],
            "acceptance_checks": ["inspect"], "non_goals": [], "decisions": [], "spec_refs": [],
            "contract_hash": "b" * 64, "baseline_sha": "a" * 40}
    plan_hash = freeze_planning_spec(plan).digest
    original = {"version": 1, "planning_spec_hash": plan_hash, "planner_provider": "planner",
                "challenger_provider": "challenger", "verdict": "needs-human-decision",
                "findings": [], "required_decisions": ["Which schema?"]}
    workload = None
    if getattr(request, "param", False):
        selection = {"task_id": "T-1", "snapshot_digest": "b" * 64, "base_revision": "a" * 40,
                     "change_id": "schema", "manifest_blob": "c" * 40}
        store.add_audit_event("workload_preflight.selection", selection)
        workload = _digest(selection)
    inputs = OperationInputs("T-1", "fixture/planning", "a" * 40, "b" * 64, workload,
                             "CHALLENGER", "a" * 40, plan_hash,
                             freeze_planning_challenge(original).digest, None)
    for event, provider, digest in [(PLANNER_RECEIPT, "planner", plan_hash),
                                    (CHALLENGER_RECEIPT, "challenger", inputs.challenge_digest)]:
        execution = store.start_execution(task_id="T-1", claim_id=None, kind=ExecutionKind.REVIEW,
                                          actor=provider, candidate_sha=inputs.baseline_sha)
        store.finish_execution(execution, ExecutionStatus.SUCCEEDED, inputs.baseline_sha)
        _record_receipt(store, event, "T-1", inputs.baseline_sha, inputs.contract_digest, digest,
                        {**command_snapshot(provider, [provider]), "execution_id": execution},
                        planning_spec_hash=plan_hash if provider == "challenger" else None,
                        review_protocol_version=2 if provider == "challenger" else None)
    try:
        yield store, inputs, plan, original
    finally:
        store.close()


@pytest.mark.parametrize("preledger_migration", [True], indirect=True)
@pytest.mark.parametrize("duplicate_at", ["before_import", "after_import", "after_reopen"])
def test_preledger_migration_reuses_exact_workload_after_identical_repeat(preledger_migration, duplicate_at):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import reserve_attempt
    from stagemesh.review_identity import command_snapshot

    store, inputs, plan, original = preledger_migration
    event = "workload_preflight.selection"
    original_selection = next(iter(store.task_audit_events(event, "T-1")))
    payload = json.loads(original_selection["payload"])
    if duplicate_at == "before_import":
        store.add_audit_event(event, payload)
    proof = operations.prepare_legacy_migration(store, inputs, plan, original)
    assert proof["selections"] == [{"event_id": original_selection["id"], "payload": payload}]
    if duplicate_at == "after_import":
        store.add_audit_event(event, payload)
    reopened = Store(store.db_path)
    try:
        if duplicate_at == "after_reopen":
            duplicate = reopened.add_audit_event(event, payload)
            # Clock adjustment cannot turn a repeated observation into a new retained proof.
            with reopened.conn:
                reopened.conn.execute("UPDATE audit_events SET created_at=? WHERE id=?",
                                      (original_selection["created_at"] - 1, duplicate))
        assert operations.prepare_legacy_migration(reopened, inputs, plan, original) == proof
        attempt = reserve_attempt(reopened, inputs, claim_id=None, command=command_snapshot("challenger", ["challenger"]))
        operations.publish_planning_success(reopened, attempt, {**original, "version": 2, "decision_requests": []})
        assert operations.completed_planning_result(reopened, inputs).execution_id == attempt.execution_id
        assert len(list(reopened.task_audit_events(operations.LEGACY_EVENT, "T-1"))) == 1
    finally:
        reopened.close()


@pytest.mark.parametrize("preledger_migration", [True], indirect=True)
@pytest.mark.parametrize("mutation", ["late_only", "late_clock_rollback", "conflict", "removed_proof"])
def test_preledger_workload_replay_refuses_unproven_selection(preledger_migration, mutation):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import OperationRefusal

    store, inputs, plan, original = preledger_migration
    event = "workload_preflight.selection"
    selection = next(iter(store.task_audit_events(event, "T-1")))
    payload = json.loads(selection["payload"])
    if mutation == "removed_proof":
        operations.prepare_legacy_migration(store, inputs, plan, original)
    retry = store.add_audit_event(event, {**payload, "manifest_blob": "d" * 40} if mutation == "conflict" else payload)
    with store.conn:
        if mutation in {"late_only", "late_clock_rollback", "removed_proof"}:
            store.conn.execute("DELETE FROM audit_events WHERE id=?", (selection["id"],))
        if mutation in {"late_clock_rollback", "removed_proof"}:
            store.conn.execute("UPDATE audit_events SET created_at=? WHERE id=?", (selection["created_at"], retry))
        if mutation == "late_clock_rollback":
            store.add_audit_event(event, payload)
    with pytest.raises(OperationRefusal, match="planning_legacy_proof_invalid") as refused:
        operations.prepare_legacy_migration(store, inputs, plan, original)
    assert isinstance(refused.value.__cause__, OperationRefusal)
    assert refused.value.__cause__.code == "planning_legacy_workload_unproven"


def test_preledger_protocol_migration_preserves_original_evidence(preledger_migration):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import EVENT, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    store, inputs, plan, original = preledger_migration
    receipts = [tuple(row) for row in store.conn.execute("SELECT * FROM audit_events ORDER BY rowid")]
    operations.prepare_legacy_migration(store, inputs, plan, original)
    attempt = reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("challenger", ["challenger"]))
    operations.publish_planning_success(store, attempt, {**original, "version": 2, "decision_requests": []})
    assert operations.completed_planning_result(store, inputs).execution_id == attempt.execution_id
    assert len(list(store.task_audit_events(EVENT, "T-1"))) == 2
    assert [tuple(row) for row in store.conn.execute("SELECT * FROM audit_events ORDER BY rowid")][:len(receipts)] == receipts
    assert [row["reason"] for row in operations.planning_authorizations(store)] == ["MIGRATE_PROTOCOL3"]


@pytest.mark.parametrize("mutation", ["duplicate", "protocol_bool", "provider_invoked", "candidate",
                                      "unknown", "wrong_actor", "altered_artifact", "duplicate_json"])
def test_preledger_migration_refuses_unproven_history(preledger_migration, mutation):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import OperationRefusal
    store, inputs, plan, original = preledger_migration
    row = next(iter(store.task_audit_events(CHALLENGER_RECEIPT, "T-1")))
    data = json.loads(row["payload"])
    if mutation == "duplicate":
        store.add_audit_event(CHALLENGER_RECEIPT, data)
    elif mutation == "duplicate_json":
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?",
                           (row["payload"].replace('"provider_invoked": true', '"provider_invoked": true, "provider_invoked": true'), row["id"]))
        store.conn.commit()
    elif mutation in {"protocol_bool", "provider_invoked"}:
        data["review_protocol_version" if mutation == "protocol_bool" else "provider_invoked"] = True if mutation == "protocol_bool" else 1
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(data), row["id"]))
        store.conn.commit()
    elif mutation == "altered_artifact":
        original = {**original, "required_decisions": ["different"]}
    else:
        field, value = {"candidate": ("candidate_sha", "f" * 40), "unknown": ("status", "UNKNOWN"),
                        "wrong_actor": ("actor", "other")}[mutation]
        store.conn.execute(f"UPDATE executions SET {field}=? WHERE id=?", (value, data["execution_id"]))
        store.conn.commit()
    with pytest.raises(OperationRefusal):
        operations.prepare_legacy_migration(store, inputs, plan, original)
    assert not list(store.task_audit_events(operations.LEGACY_EVENT, "T-1"))
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2


@pytest.mark.parametrize("state", ["RUNNING", "UNKNOWN"])
def test_preledger_migration_refuses_active_unowned_execution(preledger_migration, state):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.domain import ExecutionKind
    from stagemesh.provider_operations import OperationRefusal
    store, inputs, plan, original = preledger_migration
    execution = store.start_execution(task_id="T-1", claim_id=None, kind=ExecutionKind.REVIEW, actor="other")
    store.conn.execute("UPDATE executions SET status=? WHERE id=?", (state, execution))
    store.conn.commit()
    with pytest.raises(OperationRefusal, match="legacy_operation_unknown"):
        operations.prepare_legacy_migration(store, inputs, plan, original)


@pytest.mark.parametrize("outcome", ["unknown", "failed", "succeeded"])
def test_preledger_migration_reopen_preserves_single_allowance(preledger_migration, outcome):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.domain import ExecutionStatus
    from stagemesh.provider_operations import OperationRefusal, finish_attempt, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    store, inputs, plan, original = preledger_migration
    operations.prepare_legacy_migration(store, inputs, plan, original)
    command = command_snapshot("challenger", ["challenger"])
    first = reserve_attempt(store, inputs, claim_id=None, command=command)
    if outcome == "succeeded":
        operations.publish_planning_success(store, first, {**original, "version": 2, "decision_requests": []})
    elif outcome == "failed":
        finish_attempt(store, first, ExecutionStatus.FAILED, result="synthetic failure")
        second = reserve_attempt(store, inputs, claim_id=None, command=command)
        finish_attempt(store, second, ExecutionStatus.FAILED, result="synthetic failure")
    reopened = Store(store.db_path)
    try:
        operations.prepare_legacy_migration(reopened, inputs, plan, original)
        with pytest.raises(OperationRefusal, match={"unknown": "operation_unknown", "failed": "operation_exhausted",
                                                   "succeeded": "operation_completed"}[outcome]):
            reserve_attempt(reopened, inputs, claim_id=None, command=command)
        assert len(operations.planning_authorizations(reopened)) == 1
        assert len(list(reopened.task_audit_events(operations.LEGACY_EVENT, "T-1"))) == 1
    finally:
        reopened.close()


def test_preledger_migration_refuses_planner_alias_before_reservation(preledger_migration):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import OperationRefusal, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    store, inputs, plan, original = preledger_migration
    operations.prepare_legacy_migration(store, inputs, plan, original)
    with pytest.raises(OperationRefusal, match="planning_roles_not_independent"):
        reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("renamed", ["planner"]))
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2


@pytest.mark.parametrize("mutation", ["duplicate_import", "receipt_changed", "execution_changed", "import_extra", "import_bool"])
def test_preledger_import_revalidation_refuses_changed_evidence(preledger_migration, mutation):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import OperationRefusal, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    store, inputs, plan, original = preledger_migration
    proof = operations.prepare_legacy_migration(store, inputs, plan, original)
    if mutation == "duplicate_import":
        store.add_audit_event(operations.LEGACY_EVENT, proof)
    elif mutation == "receipt_changed":
        receipt = dict(proof["planner"]["receipt"], provider_invoked=False)
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(receipt), proof["planner"]["event_id"]))
    elif mutation == "execution_changed":
        store.conn.execute("UPDATE executions SET result='changed' WHERE id=?", (proof["planner"]["receipt"]["execution_id"],))
    else:
        store.conn.execute("UPDATE audit_events SET payload=? WHERE event_type=?",
                           (json.dumps({**proof, **({"version": True} if mutation == "import_bool" else {"extra": True})}), operations.LEGACY_EVENT))
    store.conn.commit()
    with pytest.raises(OperationRefusal):
        reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("challenger", ["challenger"]))
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2


@pytest.mark.parametrize("archive_exists", [False, True])
def test_preledger_publication_replays_retained_result_after_cut(preledger_migration, tmp_path, monkeypatch, archive_exists):
    from stagemesh import planning_execution
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import reserve_attempt
    from stagemesh.review_identity import command_snapshot
    store, inputs, plan, original = preledger_migration
    original = freeze_planning_challenge(original)
    path = planning_execution.planning_challenge_path(tmp_path, "T-1")
    path.parent.mkdir(parents=True)
    original_bytes = (original.canonical_json + "\n").encode()
    path.write_bytes(original_bytes)
    archive = path.parent / "history" / f"{path.stem}.{original.digest}.protocol2.json"
    if archive_exists:
        archive.parent.mkdir()
        archive.write_bytes(original_bytes)
    operations.prepare_legacy_migration(store, inputs, plan, json.loads(original.canonical_json))
    intent = reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("challenger", ["challenger"]))
    payload = {**json.loads(original.canonical_json), "version": 2, "decision_requests": []}
    operations.publish_planning_success(store, intent, payload)
    with monkeypatch.context() as cut:
        def fail_replace(*args):
            raise OSError("publication cut")
        cut.setattr(planning_execution.os, "replace", fail_replace)
        with pytest.raises(OSError, match="publication cut"):
            planning_execution._publish_migrated_challenge(tmp_path, "T-1", original, freeze_planning_challenge(payload))
    reopened = Store(store.db_path)
    try:
        result = operations.completed_planning_result(reopened, inputs)
        planning_execution._publish_migrated_challenge(tmp_path, "T-1", original, freeze_planning_challenge(result.payload))
        assert path.read_bytes() != original_bytes
        archive = path.parent / "history" / f"{path.stem}.{original.digest}.protocol2.json"
        assert archive.read_bytes() == original_bytes
        assert reopened.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 3
        assert len(operations.planning_authorizations(reopened)) == 1
    finally:
        reopened.close()


def test_preledger_reservation_rechecks_new_unknown_execution(preledger_migration):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.domain import ExecutionKind
    from stagemesh.provider_operations import OperationRefusal, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    store, inputs, plan, original = preledger_migration
    operations.prepare_legacy_migration(store, inputs, plan, original)
    store.start_execution(task_id="T-1", claim_id=None, kind=ExecutionKind.REVIEW, actor="other")
    with pytest.raises(OperationRefusal, match="legacy_operation_unknown"):
        reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("challenger", ["challenger"]))
    assert not operations.planning_authorizations(store)


@pytest.mark.parametrize("value", [None, []])
@pytest.mark.parametrize("location", ["retained", "unrelated"])
def test_preledger_replay_refuses_nonobject_retained_receipt(preledger_migration, value, location):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import OperationRefusal, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    store, inputs, plan, original = preledger_migration
    proof = operations.prepare_legacy_migration(store, inputs, plan, original)
    if location == "retained":
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?",
                           (json.dumps(value), proof["planner"]["event_id"]))
    else:
        import time
        import uuid
        store.conn.execute("INSERT INTO audit_events VALUES (?,?,?,?)",
                           (str(uuid.uuid4()), PLANNER_RECEIPT, json.dumps(value), time.time()))
    store.conn.commit()
    with pytest.raises(OperationRefusal):
        reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("challenger", ["challenger"]))
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
