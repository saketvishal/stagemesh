from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from test_run_ready import _project, _run
from test_spec_planning_gate import _challenge, _contract_digest, _spec

import stagemesh.cli as cli_module
from stagemesh import approved_project_spec as project_spec_module
from stagemesh.config import ConfigValidationError, load_config
from stagemesh.contract_binding import bind_task_contract
from stagemesh.contracts import ContractError, parse_contract
from stagemesh.domain import ExecutionKind, ExecutionStatus
from stagemesh.git import GitWorkspace
from stagemesh.github import GitHubResult
from stagemesh.persistence import Store
from stagemesh.planning_execution import (
    CHALLENGER_RECEIPT,
    PLANNER_RECEIPT,
    PLANNING_PROTOCOL_RETRY,
    PlanningExecutionError,
    _freeze_planner,
    _record_receipt,
    planning_execution_receipts,
)
from stagemesh.recovery import task_doctor
from stagemesh.review_identity import command_snapshot
from stagemesh.run_window import Check, WindowOptions, planned_selection, run_window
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
from stagemesh.survivor_wave import INTEGRATION_LOCAL, STAGING_REF, RepoState, RunResult, WaveHooks
from stagemesh.task_sources import ConfiguredGitHubTaskSource, DiscoveredTask, sync_source

PROVIDER = r'''
import json, pathlib, sys
mode = sys.argv[1]
prompt = sys.stdin.read()
if mode in {"approved-spec-planner", "approved-spec-challenger"} and "Refresh the README text." in prompt:
    handoff = prompt.index("StageMesh-verified specification handoff")
    assert handoff < prompt.index("Task contract:" if "Task contract:" in prompt else "Contract data:")
    assert "Verified correction: PR #25" in prompt
    assert "scope and acceptance gates still apply" in prompt
if mode == "mutate":
    pathlib.Path("README.md").write_text("provider-local mutation\n", encoding="utf-8")
if mode.startswith("approved-spec-") and "Accepted planning context for this exact contract" in prompt:
    assert "Incorporate independent review findings" in prompt
    assert pathlib.Path("README.md").read_text(encoding="utf-8") == "delivered\n"
    print(json.dumps({"decision": "PASS"}))
elif mode in {
    "planner",

    "mutate",
    "wrapped-planner",
    "aggregate-planner",
    "invalid-revision-spec-refs",
    "always-invalid-spec-refs",
    "approved-spec-planner",
}:
    if mode == "approved-spec-planner":
        assert "# Owner-approved project requirements" in prompt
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
elif mode == "approved-spec-challenger":
    assert "# Owner-approved project requirements" in prompt
    converged = "Incorporate independent review findings" in prompt
    payload = {
        "verdict": "accept" if converged else "revise",
        "findings": [] if converged else [{"kind": "missing-test", "summary": "Verify the requested output"}],
        "required_decisions": [],
    }
    for receipt in pathlib.Path.cwd().glob(".stagemesh-approved-spec-*.json"):
        payload["spec_correction_receipt"] = json.loads(receipt.read_bytes())["receipt_digest"]
    print(json.dumps(payload))
elif mode == "approved-spec-implementer":
    assert "Incorporate independent review findings" in prompt
    pathlib.Path("README.md").write_text("delivered\n", encoding="utf-8")
    print("Implemented bounded change")
elif mode == "approved-spec-reviewer":
    assert "Incorporate independent review findings" in prompt
    assert pathlib.Path("README.md").read_text(encoding="utf-8") == "delivered\n"
    print(json.dumps({"decision": "PASS"}))
elif mode == "authentication-failed":
    print("login required", file=sys.stderr)
    raise SystemExit(1)
elif mode == "human":
    print(json.dumps({
        "verdict": "needs-human-decision",
        "findings": [{"kind": "scope-risk", "summary": "Authorization was not visible"}],
        "required_decisions": ["Confirm whether this task is authorized"],
    }))
elif mode == "human-retention":
    print(json.dumps({
        "verdict": "needs-human-decision",
        "findings": [{"kind": "scope-risk", "summary": "The retention period is unspecified"}],
        "required_decisions": ["Choose the retention period"],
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


def test_window_skips_verified_decision_wait_and_selects_independent_work(tmp_path: Path) -> None:
    settings = _config(_script(tmp_path), challenger_mode="human")
    settings["governance_profile"] = "governed-sdd"
    settings["planning_gate"]["approval_authority"] = {
        "version": 1, "authority_id": "project-owner:example", "approver_id": "owner:example",
    }
    project = _project(tmp_path, ["T-1", "T-2"], config=settings)
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        store.migrate()
        for task_id in ("T-1", "T-2"):
            store.upsert_task(task_id, source_id=task_id)
        baseline = store.set_task_baseline("T-1", GitWorkspace(project).head())
        bound = bind_task_contract(store, project, "T-1", baseline)
        spec = _spec(baseline_sha=baseline, contract_hash=bound.digest, spec_refs=["README.md"])
        question = "Confirm whether this task is authorized"
        challenge = _challenge(spec, planner_provider="planner", challenger_provider="challenger", verdict="revise",
                               findings=[{"kind": "scope-risk", "summary": "The governing scope depends on an owner decision"}],
                               required_decisions=[question])
        spec_path, _ = planning_artifact_paths(project, "T-1")
        spec_path.parent.mkdir(exist_ok=True)
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        spec_path.with_name("T-1.challenge.json").write_text(json.dumps(challenge), encoding="utf-8")
        spec_hash = freeze_planning_spec(spec).digest
        frozen = freeze_planning_challenge(challenge).digest
        for provider, event, digest, plan in (("planner", PLANNER_RECEIPT, spec_hash, None),
                                             ("challenger", CHALLENGER_RECEIPT, frozen, spec_hash)):
            argv = (sys.executable, str(tmp_path / f"{provider}.py"))
            execution_id = store.start_execution(task_id="T-1", claim_id=None, kind=ExecutionKind.REVIEW, actor=provider)
            store.finish_execution(execution_id, ExecutionStatus.SUCCEEDED)
            _record_receipt(store, event, "T-1", baseline, bound.digest, digest,
                            {**command_snapshot(provider, argv, (argv,)), "execution_id": execution_id}, planning_spec_hash=plan)
        config = load_config(project)
        options = WindowOptions(tasks=["T-1", "T-2"], integration_mode=INTEGRATION_LOCAL)
        picked, skipped = planned_selection(store, options, project, config=config)
        assert picked == ["T-2"]
        assert question in skipped["T-1"]
        assert "record the decision in the governing task/spec" in skipped["T-1"]
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
        (project / "unrelated.json").write_text("{}\n", encoding="utf-8")
        git = GitWorkspace(project)
        git.run("add", "unrelated.json")
        git.run("commit", "-m", "Deliver unrelated work")
        picked, skipped = planned_selection(store, options, project, config=config)
        assert picked == ["T-2"] and question in skipped["T-1"]
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
        (project / "README.md").write_text("updated approved context\n", encoding="utf-8")
        git.run("add", "README.md")
        git.run("commit", "-m", "Revise governing context")
        revised, _ = planned_selection(store, options, project, config=config)
        assert revised == ["T-1", "T-2"]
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

    def fail_link(*_args, **_kwargs):
        raise OSError("simulated publication interruption")

    publish = "rename" if planning_execution.os.name == "nt" else "link"
    monkeypatch.setattr(planning_execution.os, publish, fail_link)

    with pytest.raises(PlanningExecutionError) as exc:
        planning_execution._write_new(target, '{"valid":true}')

    assert exc.value.code == "planning_artifact_publish_failed"
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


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


@pytest.mark.parametrize("prepared_worktree", ["none", "clean", "dirty", "hidden-edit"])
def test_governed_source_revision_replaces_plan_without_moving_git_head(
    tmp_path: Path, capsys, prepared_worktree: str,
) -> None:
    from stagemesh.workspaces import task_workspace

    project = _project(tmp_path, ["T-1"], contracts=[], config=_governed_config(_script(tmp_path)))
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    git = GitWorkspace(project)
    git.run("add", "pytest.ini")
    git.run("commit", "-m", "Configure project checks")
    backlog_path = project / ".stagemesh" / "backlog.json"
    backlog = json.loads(backlog_path.read_text(encoding="utf-8"))
    backlog["tasks"][0]["description"] = "Write blue.\n\n## Allowed files\n- `README.md`"
    backlog_path.write_text(json.dumps(backlog), encoding="utf-8")
    _, first = _run(project)
    assert first["detail"]["next_action"] == "obtain_planning_approval", first
    assert cli_module.main(["--project", str(project), "approve-planning", "--task", "T-1", "--json"]) == 0
    capsys.readouterr()
    old_spec, old_approval = load_planning_artifacts(project, "T-1")
    old_challenge = load_planning_challenge(project, "T-1")
    worktree = task_workspace(project, "T-1")
    if prepared_worktree != "none":
        (project / "unrelated.txt").write_text("Unrelated baseline advancement\n", encoding="utf-8")
        git.run("add", "unrelated.txt")
        git.run("commit", "-m", "Advance the project baseline")
        assert cli_module.main([
            "--project", str(project), "advance-baseline", "--task", "T-1", "--to", "HEAD", "--yes", "--json",
        ]) == 0, capsys.readouterr().out
        capsys.readouterr()
        assert GitWorkspace(worktree).head() == git.head()
        if prepared_worktree in ("dirty", "hidden-edit"):
            (worktree / "README.md").write_text("Preserve this existing work\n", encoding="utf-8")
            if prepared_worktree == "hidden-edit":
                GitWorkspace(worktree).run("update-index", "--assume-unchanged", "README.md")

    backlog["tasks"][0]["description"] = "Write green.\n\n## Allowed files\n- `README.md`"
    backlog_path.write_text(json.dumps(backlog), encoding="utf-8")
    _, second = _run(project, "--task", "T-1")
    if prepared_worktree in ("dirty", "hidden-edit"):
        assert "existing work is preserved" in json.dumps(second), second
        assert (worktree / "README.md").read_text(encoding="utf-8") == "Preserve this existing work\n"
        assert load_planning_artifacts(project, "T-1") == (old_spec, old_approval)
        return
    assert second["detail"]["next_action"] == "obtain_planning_approval", second
    new_spec, approval = load_planning_artifacts(project, "T-1")
    assert new_spec["baseline_sha"] == git.head()
    if prepared_worktree == "none":
        assert old_spec["baseline_sha"] == git.head()
    assert new_spec["contract_hash"] != old_spec["contract_hash"] and approval is None
    history = project / ".stagemesh" / "planning" / "history"
    archived = [json.loads(path.read_text(encoding="utf-8")) for path in history.glob("*.stale.json")]
    assert old_spec in archived and old_challenge in archived and old_approval in archived
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        contract = json.loads(store.task_contract("T-1")["canonical_json"])
        assert "Write green." in contract["objective"] and contract["allowed_files"] == ["README.md"]
        assert len(list(store.task_audit_events(PLANNER_RECEIPT, "T-1"))) == 2
        assert len(list(store.task_audit_events(CHALLENGER_RECEIPT, "T-1"))) == 2
        assert store.latest_candidate("T-1") is None
    finally:
        store.close()


def test_governed_source_scope_change_cannot_reuse_generated_approval(tmp_path: Path) -> None:
    from stagemesh.auto_plan import create_contract
    from stagemesh.task_selection import contract_state
    from stagemesh.task_sources import DiscoveredTask, sync_source

    project = _project(tmp_path, [], config=_governed_config(_script(tmp_path)))
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    try:
        source = "local-backlog"
        sync_source(store, [DiscoveredTask(source, "T-1", "Update text", body="## Allowed files\n- `README.md`")])
        create_contract(store, project, "T-1")
        binding = bind_task_contract(store, project, "T-1", GitWorkspace(project).head())
        sync_source(store, [DiscoveredTask(source, "T-1", "Update text", body="## Allowed files\n- `pytest.ini`")])
        state = contract_state(store, project, "T-1", auto_plan=True)
        assert "changed the contract scope" in state and "review the updated task" in state
        assert store.task_contract("T-1")["digest"] == binding.digest
    finally:
        store.close()


class _SpecSource(ConfiguredGitHubTaskSource):
    name = "fixture"
    last_status = "OK"

    def __init__(self, tasks: list[DiscoveredTask]):
        self.tasks = tasks

    def discover(self) -> list[DiscoveredTask]:
        return self.tasks


def _project_spec_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, merger: str = "owner", extra_spec: str = "",
):
    script = _script(tmp_path)
    settings = _governed_config(script)
    settings["github"] = {"owner": "test", "repo": "project"}
    settings["task_sources"] = [{"type": "github", "name": "fixture"}]
    settings["planning_gate"]["plan_approval"] = "approved-spec"
    settings["planning_gate"]["approval_authority"]["approver_id"] = "github:owner"
    settings["integration_ref"] = "refs/heads/wave/staging"
    settings["providers"] = {
        provider: {
            "command": shlex.join([sys.executable, str(script), f"approved-spec-{provider}"]),
            "capabilities": [capability],
        }
        for provider, capability in (
            ("planner", "REVIEW"), ("challenger", "REVIEW"),
            ("implementer", "IMPLEMENT"), ("reviewer", "REVIEW"),
        )
    }
    settings["authorization"]["unattended_providers"] = list(settings["providers"])
    settings["routing"]["pools"] = {"IMPLEMENT": ["implementer"], "REVIEW": ["planner", "challenger", "reviewer"]}
    project = _project(tmp_path, [], config=settings)
    git = GitWorkspace(project)
    git.run("branch", "-M", "main")
    (project / "SPEC.md").write_text(
        "# Owner-approved project requirements\nUpdate README.md.\n" + extra_spec, encoding="utf-8",
    )
    git.run("add", "SPEC.md")
    git.run("commit", "-m", "Publish approved specification")
    commit = git.head()
    issue = (
        f"Governing specification issue: #46\nApproved specification commit: `{commit}` "
        "([merged PR #23](https://github.com/test/project/pull/23))"
    )
    source = _SpecSource([
        DiscoveredTask("github", "4", "Update README", True, "OPEN", body=issue, labels=("stagemesh:ready",)),
        DiscoveredTask("github", "46", "Approved specification", False, "CLOSED", body=(
            f"Specification for implementation: #4\nStageMesh status: DONE\nPR #23 merged at `{commit}`."
        )),
    ])
    monkeypatch.setattr(cli_module, "task_sources_from_config", lambda _config: [source])
    monkeypatch.setattr("stagemesh.task_sources.task_sources_from_config", lambda _config: [source])
    monkeypatch.setattr("stagemesh.run_window._remote_baseline", lambda *_args, **_kwargs: git.head())
    monkeypatch.setattr(
        project_spec_module.GitHubClient, "pull_requests_for_commit", lambda *_args: GitHubResult("OK", []),
    )
    monkeypatch.setattr(
        project_spec_module.GitHubClient, "pull_request",
        lambda _client, number: GitHubResult("OK", {
            "merged": number == 23, "merge_commit_sha": commit, "merged_by": {"login": merger},
            "body": "Publishes specification #46",
        }),
    )
    (project / ".stagemesh" / "contracts" / "4.json").write_text(json.dumps({
        "objective": issue,
        "allowed_files": ["README.md"],
        "required_tests": [{
            "name": "readme",
            "command": [sys.executable, "-c", "from pathlib import Path; assert Path('README.md').read_text() == 'delivered\\n'"],
        }],
    }), encoding="utf-8")
    return project, source


@pytest.mark.parametrize("pending_issue", ["4", "46"])
def test_governed_approved_spec_waits_for_concurrent_source_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pending_issue: str,
) -> None:
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    project, source = _project_spec_case(tmp_path, monkeypatch)
    config = load_config(project)
    baseline = GitWorkspace(project).head()
    database = project / ".stagemesh" / "stagemesh.sqlite3"
    with contextlib.closing(Store(database)) as store:
        store.migrate()
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        contract = bind_task_contract(store, project, "4", baseline).contract

    fenced, release, reading = Event(), Event(), Event()

    def publish() -> None:
        with contextlib.closing(Store(database)) as writer:
            cache_source = writer.cache_source

            def pause(origin, source_id, state, status):
                cache_source(origin, source_id, state, status)
                if source_id == pending_issue and state.get("admission_pending"):
                    fenced.set()
                    assert release.wait(10)

            writer.cache_source = pause
            sync_source(writer, [task for task in source.tasks if task.source_id == pending_issue])

    def verify():
        with contextlib.closing(Store(database)) as reader:
            reader.project_spec_source_ids = {"4", "46"}
            reading.set()
            return project_spec_module.approved_project_spec(reader, project, "4", contract, baseline, config)

    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(publish)
        try:
            assert fenced.wait(5)
            verification = pool.submit(verify)
            assert reading.wait(5)
            with pytest.raises(TimeoutError):
                verification.result(timeout=0.5)
        finally:
            release.set()
        writing.result(timeout=5)
        assert verification.result(timeout=10).commit == baseline


@pytest.mark.parametrize("withdraw_after_checks", [False, True])
def test_governed_approved_spec_hosted_merge_rechecks_source_at_landing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, withdraw_after_checks: bool,
) -> None:
    from types import SimpleNamespace

    from stagemesh import fast_forward, github
    from stagemesh.autonomy import cli as autonomy_cli
    from stagemesh.autonomy.ci_diagnosis import Conclusion, GateOutcome, HostedCIRun
    from stagemesh.autonomy.dependencies import PullRequest

    project, source = _project_spec_case(tmp_path, monkeypatch)
    path = project / ".stagemesh" / "config.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["integration_ref"] = "refs/heads/main"
    settings["merging"] = {"mode": "hosted", "required_checks": ["quality"]}
    path.write_text(json.dumps(settings), encoding="utf-8")
    git = GitWorkspace(project)
    base = git.head()
    origin = tmp_path / "origin.git"
    git.run("init", "--bare", str(origin))
    git.run("remote", "add", "origin", str(origin))
    # Use Git refs for both repositories and substitute only the remote transport.
    objects = (project / ".git" / "objects").as_posix()
    (origin / "objects" / "info" / "alternates").write_bytes(f"{objects}\n".encode())
    remote = GitWorkspace(origin)
    remote.run("update-ref", "refs/heads/main", base)
    git.run("update-ref", "refs/remotes/origin/main", base)
    candidate = None
    pr = None
    changed = False
    pushes = []

    def publish(record):
        nonlocal candidate, pr
        candidate = record.integrated_candidate
        remote.run("update-ref", "refs/heads/wave/task-4", candidate)
        pr = PullRequest(24, candidate, "wave/task-4", "main", mergeable=True)
        return "https://github.com/test/project/pull/24"

    def observed_ci(sha):
        nonlocal changed
        if sha == candidate and withdraw_after_checks and not changed:
            changed = True
            source.tasks[0] = replace(source.tasks[0], eligible=False, state="CLOSED")
        return HostedCIRun(sha, {"quality": GateOutcome("quality", Conclusion.SUCCESS)})

    def run_child(task_id, max_steps):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_module.main([
                "--project", str(project), "continue", "--integration-ref", STAGING_REF,
                "--task", task_id, "--max-steps", str(max_steps), "--json",
            ])
        result = json.loads(out.getvalue())
        return RunResult(result["stop_reason"], result["message"], code)

    native_git = fast_forward.FastForwardPullRequests.bounded_git

    def bounded_git(adapter, *args, **kwargs):
        if args[0] == "ls-remote":
            sha = remote.run("rev-parse", args[2]).stdout.strip()
            return subprocess.CompletedProcess(args, 0, f"{sha}\t{args[2]}\n", "")
        if args[0] == "fetch":
            sha = remote.run("rev-parse", "refs/heads/main").stdout.strip()
            return git.run("update-ref", "refs/remotes/origin/main", sha)
        if args[0] == "push":
            assert args == ("push", "--atomic", f"--force-with-lease=refs/heads/main:{base}", "origin", f"{candidate}:refs/heads/main")
            pushes.append(candidate)
            return remote.run("update-ref", "refs/heads/main", candidate, base)
        return native_git(adapter, *args, **kwargs)

    monkeypatch.setattr(github, "detect_github_repository", lambda *_args: SimpleNamespace(owner="test", repo="project"))
    monkeypatch.setattr(autonomy_cli, "_github_token", lambda: None)
    monkeypatch.setattr(fast_forward, "GitHubHostedCI", lambda *_args: SimpleNamespace(run_for=observed_ci))
    monkeypatch.setattr(fast_forward.FastForwardPullRequests, "bind_remote", lambda _adapter: None)
    monkeypatch.setattr(fast_forward.FastForwardPullRequests, "host_policy", lambda *_args: None)
    monkeypatch.setattr(fast_forward.FastForwardPullRequests, "get", lambda *_args: pr)
    monkeypatch.setattr(fast_forward.FastForwardPullRequests, "bounded_git", bounded_git)
    monkeypatch.setattr("stagemesh.survivor_wave.subprocess_task_runner", lambda *_args, **_kwargs: run_child)
    monkeypatch.setattr("stagemesh.survivor_wave.git_gh_pr_opener", lambda *_args, **_kwargs: publish)
    monkeypatch.setattr("stagemesh.survivor_wave.gh_pr_state", lambda _project: lambda _url: "OPEN")
    monkeypatch.setattr(
        "stagemesh.run_window.run_window",
        lambda *args, **kwargs: run_window(*args, **kwargs, list_prs=lambda _project: [], runtime=RuntimeFreshness(running_from="source")),
    )
    code = cli_module.main(["--project", str(project), "run-window", "--max-tasks", "1", "--json", "--no-progress"])
    report = json.loads(capsys.readouterr().out)
    assert candidate and pr, report
    remote_sha = remote.run("rev-parse", "refs/heads/main").stdout.strip()
    if withdraw_after_checks:
        assert code != 0 and changed and not report["merged_prs"], report
        assert "implementation issue approval evidence is unavailable" in report["stop_reason"]
        assert remote_sha == git.head() == base and not pushes
    else:
        assert code == 0 and len(report["merged_prs"]) == 1, report
        assert remote_sha == git.head() == candidate and pushes == [candidate]
    with contextlib.closing(Store(project / ".stagemesh" / "stagemesh.sqlite3")) as store:
        assert not store.planning_approval_receipts("4")


def _refresh_project_spec(
    project: Path, monkeypatch: pytest.MonkeyPatch, *, bulk: bool = False, extra_spec: str = "",
):
    git = GitWorkspace(project)
    git.run("switch", "-c", "spec-refresh")
    (project / "SPEC.md").write_text(
        "# Owner-approved project requirements\nRefresh the README text.\n" + extra_spec, encoding="utf-8",
    )
    if bulk:
        for index in range(33):
            (project / f"other-{index}.md").write_text(
                "OUTSIDE APPROVED TASK DOCS\n~~~stagemesh-required-tests\ninvalid\n~~~\n",
                encoding="utf-8",
            )
    git.run("add", "SPEC.md", *(f"other-{index}.md" for index in range(33) if bulk))
    git.run("commit", "-m", "Revise spec")
    git.run("switch", "main")
    git.run("merge", "--no-ff", "spec-refresh", "-m", "Merge approved spec revision")
    revision = git.head()
    pulls = [{"number": 25, "merge_commit_sha": revision, "merged_at": "2026-01-01T00:00:00Z"}]
    payload = {
        "merged": True, "merge_commit_sha": revision, "merged_by": {"login": "owner"},
        "base": {"repo": {"full_name": "test/project"}}, "body": "## Review scope\n\n- #4 revises the approved contract.",
    }
    original = project_spec_module.GitHubClient.pull_request
    monkeypatch.setattr(
        project_spec_module.GitHubClient, "pull_requests_for_commit",
        lambda _client, sha: GitHubResult("OK", pulls if sha == revision else []),
    )
    monkeypatch.setattr(
        project_spec_module.GitHubClient, "pull_request",
        lambda client, number: GitHubResult("OK", payload) if number == 25 else original(client, number),
    )
    return revision, pulls, payload


@pytest.mark.parametrize("bulk_refresh", [False, True])
def test_governed_approved_project_spec_replans_and_opens_a_pr_without_plan_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bulk_refresh: bool,
) -> None:
    project, source = _project_spec_case(tmp_path, monkeypatch)
    config_path = project / ".stagemesh" / "config.json"
    approved_mode = config_path.read_text(encoding="utf-8")
    operator_mode = json.loads(approved_mode)
    operator_mode["planning_gate"]["plan_approval"] = "operator"
    for role in ("planner", "challenger"):
        operator_mode["providers"][role]["command"] = shlex.join([sys.executable, str(_script(tmp_path)), role])
    config_path.write_text(json.dumps(operator_mode), encoding="utf-8")
    _, old_run = _run(project, "--task", "4")
    assert old_run["stop_reason"] == "REFUSED:approval_missing", old_run
    prior_plan, _ = load_planning_artifacts(project, "4")
    config_path.write_text(approved_mode, encoding="utf-8")
    git = GitWorkspace(project)
    pin = git.head()
    original_source = source.tasks[0].body
    focused = {"name": "focused readme", "command": [
        sys.executable, "-c", "from pathlib import Path; assert Path('README.md').read_text() == 'delivered\\n'; "
        "assert '<!--keep-->' == '\\x3c!--keep-->'",
    ]}
    if bulk_refresh:
        _refresh_project_spec(
            project, monkeypatch, bulk=True,
            extra_spec=(
                "\n~~~~markdown\n~~~stagemesh-required-tests\nexample, not a declaration\n~~~\n~~~~\n"
                "<!--\n~~~stagemesh-required-tests\nhidden, not a declaration\n~~~\n-->\n"
                "~~~stagemesh-required-tests\n" + json.dumps({"implementation_issue": 5, "required_tests": [focused]}) + "\n~~~\n"
                "~~~stagemesh-required-tests\n" + json.dumps({"implementation_issue": 4, "required_tests": [focused]}) + "\n~~~\n"
            ),
        )
    original = git.head()
    git.run("branch", "wave/staging")
    published: list[str] = []

    def run_child(task_id: str, max_steps: int) -> RunResult:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli_module.main([
                "--project", str(project), "run-ready", "--task", task_id, "--json", "--max-steps", str(max_steps),
            ])
        result = json.loads(output.getvalue())
        return RunResult(result["stop_reason"], result["message"], code)

    def open_pr(record) -> str:
        candidate = record.integrated_candidate
        assert candidate == git.run("rev-parse", STAGING_REF).stdout.strip()
        assert git.run("show", f"{candidate}:README.md").stdout == "delivered\n"
        published.append(candidate)
        return "https://github.com/test/project/pull/24"

    monkeypatch.setattr("stagemesh.survivor_wave.git_gh_pr_opener", lambda *_args, **_kwargs: open_pr)
    with contextlib.closing(Store(project / ".stagemesh" / "stagemesh.sqlite3")) as store:
        store.migrate()
        config = load_config(project)
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        if bulk_refresh:
            contract = bind_task_contract(store, project, "4", pin).contract
            before = project_spec_module.approved_project_spec(store, project, "4", contract, pin, config)
            after = project_spec_module.approved_project_spec(store, project, "4", contract, original, config)
            assert after.commit == original and after.paths == before.paths == ("SPEC.md",)
            assert after.digest != before.digest and "Refresh the README text." in after.prompt
            assert "OUTSIDE APPROVED TASK DOCS" not in after.prompt
            assert [check.name for check in after.required_tests] == ["focused readme"]
            assert [check.name for check in contract.required_tests] == ["readme"]
        production_hooks = cli_module._wave_hooks(
            project, store, base_ref="refs/heads/main", staging_ref=STAGING_REF,
            advance_ref=STAGING_REF, local=False, no_pr=False,
        )
        report = run_window(
            store, project, config,
            WindowOptions(max_tasks=1, max_steps_per_task=8, open_prs=True),
            WaveHooks(
                run_child, production_hooks.advance_baseline,
                open_pr=production_hooks.open_pr,
                target_sha=lambda: git.run("rev-parse", STAGING_REF).stdout.strip(),
                is_ancestor=lambda before, after: git.run("merge-base", "--is-ancestor", before, after, check=False).returncode == 0,
                repo_state=lambda: RepoState(main_ref="main", main_sha=git.head(), origin_sha=original, relation="in_sync"),
                main_sha=git.head,
                verify_publication=production_hooks.verify_publication,
            ),
            base_ref="refs/heads/main", staging_ref=STAGING_REF,
            runtime=RuntimeFreshness(running_from="source"),
            list_prs=lambda _project: [],
            live_baseline=Check("repo", True, "fixture main is current", revision=original),
        )
        assert report.ok and len(published) == 1, json.dumps(report.to_dict())
        assert report.tasks[0].landing == "pr_opened"
        if bulk_refresh:
            revised = json.loads(store.task_contract("4")["canonical_json"])
            assert revised["allowed_files"] == ["README.md"]
            assert revised["required_tests"][-1]["command"] == focused["command"]
            assert revised["required_tests"][-1]["name"] == focused["name"]
            assert len(list(store.task_audit_events("contract.approved_tests_bound", "4"))) == 1
            evidence = store.conn.execute(
                "SELECT payload FROM evidence WHERE task_id='4' AND kind='VALIDATION' AND status='PASSED'",
            ).fetchone()
            assert focused["name"] in json.loads(evidence[0])["validation_reuse"]["ran"]
        assert not store.planning_approval_receipts("4")
        assert len(list(store.task_audit_events(PLANNER_RECEIPT, "4"))) == 3
        assert len(list(store.task_audit_events(CHALLENGER_RECEIPT, "4"))) == 3
        assert len(list(store.task_audit_events("planning.project_spec_verified", "4"))) == 1 + bulk_refresh
        assert source.tasks[0].body == original_source
        guard = production_hooks.verify_publication
        assert guard is not None
        source.tasks[0] = replace(source.tasks[0], body=source.tasks[0].body + "\nAdditional requirement.")
        with pytest.raises(RuntimeError, match="cannot publish under the current planning approval policy"):
            guard([report.tasks[0]])
        assert len(published) == 1
        source.tasks[0] = replace(source.tasks[0], body=original_source)
        (project / "SPEC.md").write_text("Changed after implementation\n", encoding="utf-8")
        git.run("add", "SPEC.md")
        git.run("commit", "-m", "Advance the live base")
        with pytest.raises(RuntimeError, match="specification documents changed on the current PR base"):
            guard([report.tasks[0]])
    history = project / ".stagemesh" / "planning" / "history"
    assert prior_plan in [json.loads(path.read_text(encoding="utf-8")) for path in history.glob("4.spec.*.stale.json")]
    spec, approval = load_planning_artifacts(project, "4")
    assert approval is None
    assert spec is not None and "Incorporate independent review findings" in spec["behavior"]
    assert load_planning_challenge(project, "4")["verdict"] == "accept"


@pytest.mark.parametrize(
    "problem",
    ["other-merger", "wrong-commit", "wrong-repo", "unrelated-issue", "quoted-issue", "ambiguous",
     "intermediate", "side-parent", "side-parent-unchanged", "reverted"],
)
def test_governed_approved_spec_refuses_unproven_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str) -> None:
    project, _ = _project_spec_case(tmp_path, monkeypatch)
    git = GitWorkspace(project)
    pin = git.head()
    if problem in ("intermediate", "reverted"):
        (project / "SPEC.md").write_text("Unapproved intermediate change", encoding="utf-8")
        git.run("add", "SPEC.md")
        git.run("commit", "-m", "Unapproved intermediate change")
    elif problem in ("side-parent", "side-parent-unchanged"):
        git.run("switch", "-C", "main", f"{pin}^")
        git.run("merge", "--no-ff", pin, "-m", "Import pin through a side parent")
    if problem == "reverted":
        git.run("restore", "--source", pin, "--staged", "--worktree", "--", "SPEC.md")
        git.run("commit", "-m", "Revert unapproved specification edit")
    elif problem != "side-parent-unchanged":
        _, pulls, payload = _refresh_project_spec(project, monkeypatch)
        if problem == "ambiguous":
            pulls.append({**pulls[0], "number": 26})
        overrides = {
            "other-merger": {"merged_by": {"login": "other"}},
            "wrong-commit": {"merge_commit_sha": "0" * 40},
            "wrong-repo": {"base": {"repo": {"full_name": "elsewhere/project"}}},
            "unrelated-issue": {"body": "- #40 is in scope. See #4 for background."},
            "quoted-issue": {"body": "~~~md\n- #4 is in scope\n~~~\n> - #4\n\t- #4\n<!--\n- #4 needs work\n-->"},
        }
        payload.update(overrides.get(problem, {}))
    revision = git.head()
    code, result = _run(project, "--task", "4")
    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution", result
    assert result["detail"]["next_action"] == "approved_project_spec_required"
    assert git.head() == revision
    with contextlib.closing(Store(project / ".stagemesh" / "stagemesh.sqlite3")) as store:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0


@pytest.mark.parametrize("problem", ["non-owner-merge", "missing-source", "changed-spec"])
def test_governed_approved_spec_refuses_before_planner_or_implementation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str,
) -> None:
    project, source = _project_spec_case(tmp_path, monkeypatch, merger="other" if problem == "non-owner-merge" else "owner")
    if problem == "missing-source":
        source.tasks.pop()
    elif problem == "changed-spec":
        (project / "SPEC.md").write_text("Unapproved change\n", encoding="utf-8")
        git = GitWorkspace(project)
        git.run("add", "SPEC.md")
        git.run("commit", "-m", "Change specification without updating approval")
    code, result = _run(project, "--task", "4")
    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution", result
    assert result["detail"]["next_action"] == "approved_project_spec_required"
    with contextlib.closing(Store(project / ".stagemesh" / "stagemesh.sqlite3")) as store:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0


@pytest.mark.parametrize("declaration", [
    "[{\"name\":\"readme\",\"command\":[\"echo\",\"different\"]}]",
    "[{\"name\":\"invalid\",\"command\":[]}]",
    "[{\"name\":\"invalid\",\"command\":\"echo guessed\"}]",
    "[{\"name\":\"invalid\",\"name\":\"duplicate\",\"command\":[\"echo\",\"x\"]}]",
    "[{\"name\":\"invalid\",\"command\":[\"echo\",\" padded \"]}]",
    "[" * 3000 + "]" * 3000,
])
def test_governed_approved_spec_holds_invalid_or_conflicting_required_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declaration: str,
) -> None:
    project, _ = _project_spec_case(tmp_path, monkeypatch)
    _refresh_project_spec(
        project, monkeypatch,
        extra_spec="\n~~~stagemesh-required-tests\n{\"implementation_issue\":4,\"required_tests\":" + declaration + "}\n~~~\n",
    )
    code, result = _run(project, "--task", "4")
    assert code != 0 and result["stop_reason"] == "REFUSED:planning_execution", result
    assert result["detail"]["next_action"] == "approved_project_spec_required"
    with contextlib.closing(Store(project / ".stagemesh" / "stagemesh.sqlite3")) as store:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
        assert not list(store.task_audit_events("contract.approved_tests_bound", "4"))


@pytest.mark.parametrize("case", ["python", "node", "missing", "owner-hold"])
def test_governed_scoped_test_rule_replans_and_executes_without_a_task_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from stagemesh.planning_execution import ensure_executed_planning

    project, _ = _project_spec_case(tmp_path, monkeypatch)
    git = GitWorkspace(project)
    if case == "node":
        if shutil.which("node") is None:
            pytest.skip("Node is unavailable for the native test fixture")
        test_file, pattern, runner = "checks/delivery.test.mjs", "checks/*.test.mjs", ["node", "--test"]
        script = (
            "import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
            "import { readFileSync } from 'node:fs';\n"
            "test('delivers', () => assert.equal(readFileSync('README.md', 'utf8').trimEnd(), 'delivered'));\n"
        )
    else:
        test_file, pattern, runner = "checks/test_delivery.py", "checks/test_*.py", [sys.executable]
        script = "from pathlib import Path\nassert Path('README.md').read_text() == 'delivered\\n'\n"
    if case != "missing":
        (project / "checks").mkdir()
        (project / test_file).write_text(script, encoding="utf-8")
        git.run("add", test_file)
        git.run("commit", "-m", "Establish the local test runner fixture")
    git.run("branch", "wave/staging")
    contract_path = project / ".stagemesh" / "contracts" / "4.json"
    contract = json.loads(contract_path.read_bytes())
    contract["allowed_files"].append(test_file)
    contract_path.write_text(json.dumps(contract), encoding="utf-8")

    config_path = project / ".stagemesh" / "config.json"
    settings = json.loads(config_path.read_bytes())
    checker = tmp_path / "validation-reviewer.py"
    legacy_decisions = ["Choose an automated test command", "Choose the retention period"] if case == "owner-hold" else []
    checker.write_text(
        "import json, sys\n"
        "prompt = sys.stdin.read()\n"
        "if 'Accepted planning context for this exact contract' in prompt:\n"
        "    payload = dict(decision='PASS')\n"
        "elif 'scoped:delivery:' in prompt:\n"
        "    assert 'project-configured scoped validation' in prompt.lower()\n"
        "    payload = dict(verdict='accept', findings=[], required_decisions=[])\n"
        "else:\n"
        f"    payload = dict(verdict={'needs-human-decision' if legacy_decisions else 'accept'!r}, findings=[], required_decisions={legacy_decisions!r})\n"
        "print(json.dumps(payload))\n", encoding="utf-8",
    )
    settings["providers"]["challenger"]["command"] = shlex.join([sys.executable, str(checker)])
    planner = _script(tmp_path)
    planner.write_text(
        planner.read_text(encoding="utf-8").replace('    assert "Incorporate independent review findings" in prompt\n', ""),
        encoding="utf-8",
    )
    implementation = tmp_path / "implement-delivery.py"
    implements = "from pathlib import Path\nPath('README.md').write_bytes(b'delivered\\n')\n"
    if case == "missing":
        implements += (
            "import sys\n"
            "if 'scoped test must be a regular file' in sys.stdin.read():\n"
            "    Path('checks').mkdir(exist_ok=True)\n"
            f"    Path({test_file!r}).write_text({script!r}, encoding='utf-8')\n"
        )
    implementation.write_text(implements, encoding="utf-8")
    review = tmp_path / "review-delivery.py"
    review.write_text(
        "from pathlib import Path\nassert Path('README.md').read_text() == 'delivered\\n'\n"
        "print('{\"decision\":\"PASS\"}')\n", encoding="utf-8",
    )
    settings["providers"]["implementer"]["command"] = shlex.join([sys.executable, str(implementation)])
    settings["providers"]["reviewer"]["command"] = shlex.join([sys.executable, str(review)])
    config_path.write_text(json.dumps(settings), encoding="utf-8")
    db = project / ".stagemesh" / "stagemesh.sqlite3"
    with contextlib.closing(Store(db)) as initial:
        initial.migrate()
        prior = load_config(project)
        cli_module._sync_all_sources(initial, project, prior, None, integration_ref="refs/heads/main")
        baseline = initial.set_task_baseline("4", git.head())
        bound = bind_task_contract(initial, project, "4", baseline)
        ensure_executed_planning(initial, project, "4", bound.digest, bound.canonical_json, baseline, prior)
    saved = load_planning_challenge(project, "4")
    assert saved["required_decisions"] == legacy_decisions

    settings["planning_gate"]["scoped_test_rules"] = {
        "delivery": {"match": pattern, "command": [*runner, "{test_file}"]},
        "unrelated": {"match": "different-project/tests/*.mjs", "command": ["node", "--test", "{test_file}"]},
    }
    config_path.write_text(json.dumps(settings), encoding="utf-8")
    if case == "python":
        copy = tmp_path / "alternate-config.json"
        copy.write_bytes(config_path.read_bytes())
        with pytest.raises(ConfigValidationError, match="protected project-root configuration"):
            load_config(project, copy)
        valid = config_path.read_text(encoding="utf-8")
        duplicate = valid.replace('"delivery": {', '"delivery": {}, "delivery": {', 1)
        config_path.write_text(duplicate, encoding="utf-8")
        with pytest.raises(ConfigValidationError, match="unique JSON fields"):
            load_config(project)
        without_rules = dict(settings["planning_gate"])
        del without_rules["scoped_test_rules"]
        duplicate = valid[:-1] + ', "planning_gate": ' + json.dumps(without_rules) + "}"
        config_path.write_text(duplicate, encoding="utf-8")
        with pytest.raises(ConfigValidationError, match="unique JSON fields"):
            load_config(project)
        config_path.write_text(valid, encoding="utf-8")
    config = load_config(project)

    def run_fixture(*args: str) -> RunResult:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_module.main(["--project", str(project), "run-ready", "--json", *args])
        result = json.loads(out.getvalue())
        return RunResult(result["stop_reason"], result["message"], code)

    with contextlib.closing(Store(db)) as store:
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        selected, skipped = planned_selection(store, WindowOptions(), project, config=config, base_ref="refs/heads/main")
        if case == "owner-hold":
            assert not selected and "Choose the retention period" in skipped["4"]
            result = run_fixture("--task", "4")
            assert "saved owner decision" in result.message
            assert load_planning_challenge(project, "4") == saved
            assert store.latest_candidate("4") is None
            assert not list(store.task_audit_events("contract.approved_tests_bound", "4"))
            return
        assert selected == ["4"], skipped
        root_revision = git.head()
        hooks = cli_module._wave_hooks(
            project, store, base_ref="refs/heads/main", staging_ref=STAGING_REF,
            advance_ref=STAGING_REF, local=False, no_pr=False,
        )
        published = []

        def open_pr(record) -> str:
            published.append(record.integrated_candidate)
            return "https://github.com/test/project/pull/24"

        report = run_window(
            store, project, config, WindowOptions(max_tasks=1),
            WaveHooks(
                lambda task, steps: run_fixture("--task", task, "--max-steps", str(steps)), hooks.advance_baseline,
                open_pr=open_pr, verify_publication=hooks.verify_publication,
                target_sha=lambda: git.run("rev-parse", STAGING_REF).stdout.strip(),
                is_ancestor=lambda old, new: git.run("merge-base", "--is-ancestor", old, new, check=False).returncode == 0,
                repo_state=lambda: RepoState(main_ref="main", main_sha=root_revision, origin_sha=root_revision, relation="in_sync"),
                main_sha=git.head,
            ),
            base_ref="refs/heads/main", staging_ref=STAGING_REF, runtime=RuntimeFreshness(running_from="source"),
            list_prs=lambda _project: [], live_baseline=Check("repo", True, "fixture main is current", revision=root_revision),
        )
        assert report.tasks[0].landing == "pr_opened" and len(published) == 1, report.to_dict()
        name = f"scoped:delivery:{test_file}"
        revised = json.loads(store.task_contract("4")["canonical_json"])
        assert revised["allowed_files"] == contract["allowed_files"]
        assert [check["name"] for check in revised["required_tests"]] == ["readme", name]
        receipt = store.conn.execute("SELECT payload FROM evidence WHERE task_id='4' AND kind='VALIDATION' AND status='PASSED'").fetchone()
        assert name in json.loads(receipt[0])["validation_reuse"]["ran"]
        if case == "missing":
            failed = store.conn.execute("SELECT payload FROM evidence WHERE task_id='4' AND kind='VALIDATION' AND status='FAILED'").fetchone()
            assert json.loads(failed[0])["findings"][0] == {
                "code": "scoped_test_missing", "path": test_file, "message": f"scoped test must be a regular file: {test_file}",
            }
            assert store.task_remediation_count("4", "VALIDATE") == 1
        if case == "python":
            del settings["planning_gate"]["scoped_test_rules"]
            config_path.write_text(json.dumps(settings), encoding="utf-8")
            with pytest.raises(ContractError, match="withdrew previously bound checks"):
                project_spec_module.verify_approved_checks_before_execution(
                    store, project, "4", parse_contract(revised), root_revision, load_config(project), STAGING_REF,
                    candidate_sha=published[0],
                )


@pytest.mark.parametrize("case", ["workspace", "workflow", "owner-hold"])
def test_governed_saved_validation_hold_recovers_with_verified_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from stagemesh.planning_execution import ensure_executed_planning

    workflow = ".github/workflows/quality.yml"
    workspace = "packages/common"
    target = f"{workspace}/test/contracts.test.ts" if case == "workspace" else "scripts/quality/gate.test.mjs"
    if case == "workspace":
        approved = "\n- [ ] Run \x60npm run check\x60 on the candidate.\n- [ ] Record scoped test evidence and internal acceptance.\n"
        questions = [
            f"Whether {workspace}/package.json (and/or root package.json) needs a scope revision to in-scope allowed_files "
            "so the new test file can be wired into an automated gate (npm run check / npm test), or whether manual, "
            "unenforced evidence is acceptable for this task's IMPL-03/IMPL-04 acceptance.",
            f"Which concrete toolchain executes contracts.test.ts (node --test against tsc-built dist, a TS loader, "
            f"or another runner), since no test framework or script currently exists in {workspace} and the plan does not pin one.",
        ]
    else:
        approved = f"\n- [ ] C10: Verify the matrix and run \x60node --test {target}\x60 on the explicit candidate checkout.\n"
        questions = [
            f"Decide how the focused test suite ({target}) is wired into the actual CI gate given package.json is out of scope, "
            "so the contract's required_tests entry ('npm run check') genuinely covers the new evidence.",
        ]
    if case == "owner-hold":
        questions.append("Choose the required owner retention period")
    if case != "owner-hold":
        if not shutil.which("node") or not shutil.which("npm"):
            pytest.skip("Node and npm are unavailable for the execution fixture")
        version = subprocess.check_output(["node", "--version"], text=True)
        if case == "workspace" and int(version.partition(".")[0].removeprefix("v")) < 24:
            pytest.skip("Node 24 is required for native TypeScript in this fixture")

    project, _ = _project_spec_case(tmp_path, monkeypatch, extra_spec=approved)
    git = GitWorkspace(project)
    original_workflow = (
        "name: Quality\non: pull_request\njobs:\n  quality:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: actions/setup-node@v4\n        with:\n          node-version: 24\n      - run: npm run check\n"
    )
    focused_workflow = (
        "  focused:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: actions/checkout@v4\n        with:\n          ref: ${{ github.event.pull_request.head.sha }}\n"
        f"      - uses: actions/setup-node@v4\n        with:\n          node-version: 24\n      - run: node --test {target}\n"
    )
    (project / workflow).parent.mkdir(parents=True)
    (project / workflow).write_text(original_workflow, encoding="utf-8")
    package = {"name": "fixture-root", "private": True, "scripts": {"check": "node --version"}}
    if case == "workspace":
        package.update({"workspaces": ["packages/*"], "scripts": {
            "check": "npm run build", "build": "npm run build --workspace @fixture/common",
        }})
        (project / workspace).mkdir(parents=True)
        (project / workspace / "package.json").write_text(json.dumps({
            "name": "@fixture/common", "type": "module", "scripts": {"build": "tsc -p tsconfig.json"},
        }), encoding="utf-8")
        (project / workspace / "tsconfig.json").write_text(json.dumps({"compilerOptions": {"outDir": "dist"}}), encoding="utf-8")
        toolchain = tmp_path / "toolchain"
        toolchain.mkdir()
        # The fixture supplies deterministic emitted JavaScript. npm and the native Node TypeScript test actually run.
        emit = toolchain / "emit.cjs"
        emit.write_text(
            "const fs=require('node:fs'); fs.mkdirSync('dist',{recursive:true}); "
            "fs.writeFileSync('dist/index.js','export const answer = 42;');\n", encoding="utf-8",
        )
        if sys.platform == "win32":
            (toolchain / "tsc.cmd").write_text(f'@node "{emit}"\n', encoding="utf-8")
        else:
            script = toolchain / "tsc"
            script.write_text(f'#!/bin/sh\nnode "{emit}"\n', encoding="utf-8")
            script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{toolchain}{os.pathsep}{os.environ['PATH']}")
    (project / "package.json").write_text(json.dumps(package), encoding="utf-8")
    git.run("add", "package.json", ".github", *([workspace] if case == "workspace" else []))
    git.run("commit", "-m", "Establish verified project tooling")
    baseline = git.head()
    git.run("branch", "wave/staging")
    contract_path = project / ".stagemesh" / "contracts" / "4.json"
    raw = json.loads(contract_path.read_bytes())
    raw["allowed_files"] = [target] if case == "workspace" else [workflow, target]
    raw["required_tests"] = [{"name": "aggregate", "command": ["npm", "run", "check"]}]
    contract_path.write_text(json.dumps(raw), encoding="utf-8")

    settings_path = project / ".stagemesh" / "config.json"
    settings = json.loads(settings_path.read_bytes())
    planner = tmp_path / "validation-planner.py"
    planner.write_text(
        "import json, sys\nprompt=sys.stdin.read()\n"
        "if 'Accepted planning context for this exact contract' in prompt: print(json.dumps(dict(decision='PASS')))\n"
        f"else: print(json.dumps(dict(behavior=['Implement in scope'], affected_paths={raw['allowed_files']!r}, "
        "acceptance_checks=['Run required checks'])))\n", encoding="utf-8",
    )
    challenger = tmp_path / "validation-challenger.py"
    challenger.write_text(
        "import json, sys\nprompt=sys.stdin.read()\n"
        "if 'Accepted planning context for this exact contract' in prompt: payload=dict(decision='PASS')\n"
        "elif 'Verified additive validation:' in prompt and 'recovery:node-test:' in prompt:\n"
        "    payload=dict(verdict='accept', findings=[], required_decisions=[])\n"
        f"else: payload=dict(verdict='needs-human-decision', findings=[], required_decisions={questions!r})\n"
        "print(json.dumps(payload))\n", encoding="utf-8",
    )
    test_text = (
        "import test from 'node:test'; import assert from 'node:assert/strict';\n"
        + ("import {answer} from '../dist/index.js'; const value: number = answer;\n" if case == "workspace" else "const value = 42;\n")
        + "test('executed named focused check', () => assert.equal(value, 42));\n"
    )
    implementer = tmp_path / "validation-implementation.py"
    workflow_write = ""
    if case == "workflow":
        wrapped = original_workflow + focused_workflow.replace(
            f"      - run: node --test {target}\n",
            f"      - run: npm ci\n      - run: |\n          node --test {target}\n",
        )
        workflow_write = (
            "import sys\nprompt = sys.stdin.read()\n"
            f"body = {wrapped!r}\n"
            "if 'Findings recorded against candidate' in prompt:\n"
            "    start = prompt.index('  stagemesh-focused-test:\\n')\n"
            f"    command = '      - run: node --test {target}'\n"
            "    body += prompt[start:prompt.index(command, start) + len(command)] + '\\n'\n"
            f"Path({workflow!r}).write_text(body, encoding='utf-8')\n"
        )
    implementer.write_text(
        "from pathlib import Path\n"
        f"target=Path({target!r}); target.parent.mkdir(parents=True, exist_ok=True)\n"
        f"target.write_text({test_text!r}, encoding='utf-8')\n"
        + workflow_write,
        encoding="utf-8",
    )
    settings["providers"]["planner"]["command"] = shlex.join([sys.executable, str(planner)])
    settings["providers"]["challenger"]["command"] = shlex.join([sys.executable, str(challenger)])
    settings["providers"]["implementer"]["command"] = shlex.join([sys.executable, str(implementer)])
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    config = load_config(project)
    db = project / ".stagemesh" / "stagemesh.sqlite3"
    with contextlib.closing(Store(db)) as store:
        store.migrate()
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        store.set_task_baseline("4", baseline)
        bound = bind_task_contract(store, project, "4", baseline)
        with monkeypatch.context() as old:
            old.setattr(project_spec_module, "verified_node_recovery", lambda *_args: None)
            ensure_executed_planning(store, project, "4", bound.digest, bound.canonical_json, baseline, config)
            assert planned_selection(store, WindowOptions(), project, config=config, base_ref="refs/heads/main")[0] == []
        assert load_planning_challenge(project, "4")["required_decisions"] == questions
        selected, skipped = planned_selection(store, WindowOptions(), project, config=config, base_ref="refs/heads/main")
        if case == "owner-hold":
            assert not selected and "Choose the required owner retention period" in skipped["4"]
            assert load_planning_challenge(project, "4")["required_decisions"] == questions
            assert store.latest_candidate("4") is None
            return
        assert selected == ["4"], skipped

        def run_child(task: str, steps: int) -> RunResult:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = cli_module.main(["--project", str(project), "run-ready", "--task", task, "--max-steps", str(steps), "--json"])
            result = json.loads(output.getvalue())
            return RunResult(result["stop_reason"], result["message"], code)

        hooks = cli_module._wave_hooks(
            project, store, base_ref="refs/heads/main", staging_ref=STAGING_REF, advance_ref=STAGING_REF, local=False, no_pr=False,
        )
        window = run_window(
            store, project, config, WindowOptions(max_tasks=1),
            WaveHooks(
                run_child, hooks.advance_baseline,
                open_pr=lambda _record: "https://github.com/test/project/pull/24", verify_publication=hooks.verify_publication,
                target_sha=lambda: git.run("rev-parse", STAGING_REF).stdout.strip(),
                is_ancestor=lambda old, new: git.run("merge-base", "--is-ancestor", old, new, check=False).returncode == 0,
                repo_state=lambda: RepoState(main_ref="main", main_sha=baseline, origin_sha=baseline, relation="in_sync"),
                main_sha=git.head,
            ),
            base_ref="refs/heads/main", staging_ref=STAGING_REF, runtime=RuntimeFreshness(running_from="source"),
            list_prs=lambda _project: [], live_baseline=Check("repo", True, "fixture main is current", revision=baseline),
        )
        assert window.tasks[0].landing == "pr_opened", window.to_dict()
        assert load_planning_challenge(project, "4")["required_decisions"] == []
        saved = json.loads(store.task_contract("4")["canonical_json"])
        assert saved["allowed_files"] == raw["allowed_files"]
        assert [gate["command"] for gate in saved["required_tests"]] == [["npm", "run", "check"], ["node", "--test", target]]
        row = store.conn.execute("SELECT payload FROM evidence WHERE task_id='4' AND kind='VALIDATION' AND status='PASSED'").fetchone()
        assert json.loads(row[0])["validation_reuse"]["ran"] == ["aggregate", f"recovery:node-test:{target}"]
        if case == "workflow":
            failed, = store.conn.execute("SELECT payload FROM evidence WHERE task_id='4' AND kind='VALIDATION' AND status='FAILED'")
            finding, = json.loads(failed["payload"])["findings"]
            assert finding["code"] == "scoped_workflow_unverified"
            assert "  stagemesh-focused-test:\n" in finding["message"]
            assert store.task_remediation_count("4", "VALIDATE") == 1


def test_governed_approved_spec_tests_do_not_reopen_an_unchanged_owner_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    declaration = {"implementation_issue": 4, "required_tests": [
        {"name": "focused", "command": [sys.executable, "-c", "pass"]},
    ]}
    project, _ = _project_spec_case(
        tmp_path, monkeypatch, extra_spec="\n~~~stagemesh-required-tests\n" + json.dumps(declaration) + "\n~~~\n",
    )
    config_path = project / ".stagemesh" / "config.json"
    settings = json.loads(config_path.read_text(encoding="utf-8"))
    settings["providers"]["challenger"]["command"] = shlex.join([sys.executable, str(_script(tmp_path)), "human-retention"])
    config_path.write_text(json.dumps(settings), encoding="utf-8")

    verify = project_spec_module.approved_project_spec

    def previous_runtime(*args, **kwargs):
        return replace(verify(*args, **kwargs), required_tests=())

    with monkeypatch.context() as old:
        old.setattr(project_spec_module, "approved_project_spec", previous_runtime)
        old.setattr("stagemesh.planning_execution.approved_project_spec", previous_runtime)
        _, old_result = _run(project, "--task", "4")
    assert old_result["stop_reason"] == "REFUSED:planning_gate", old_result
    challenge = load_planning_challenge(project, "4")
    assert challenge["required_decisions"] == ["Choose the retention period"]

    config = load_config(project)
    with contextlib.closing(Store(project / ".stagemesh" / "stagemesh.sqlite3")) as store:
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        tasks, skipped = planned_selection(
            store, WindowOptions(tasks=["4"]), project, config=config, base_ref="refs/heads/main",
        )
        assert not tasks and "Choose the retention period" in skipped["4"]
        executions = store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0]
        _, refusal = _run(project, "--task", "4")
        assert "saved owner decision is still open" in refusal["message"], refusal
        assert not list(store.task_audit_events("contract.approved_tests_bound", "4"))
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == executions
    assert load_planning_challenge(project, "4") == challenge


@pytest.mark.parametrize("case", [
    "resolved", "mixed", "mixed-advanced", "persisted-advance", "interrupted", "already-reviewed", "compound",
    "verified-proof-held", "verified-proof-revise", "verified-proof-revise-mixed",
    "verified-proof-rechecked", "verified-proof-rechecked-mixed",
    "verified-proof-rephrased", "verified-proof-rephrased-mixed",
    "verified-proof-receipt-objection", "verified-proof-receipt-objection-mixed",
    "verified-proof-receipt-objection-compound",
])
def test_governed_approved_spec_rechecks_a_legacy_revision_hold_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, case: str,
) -> None:
    import stagemesh.planning_execution as execution

    project, _ = _project_spec_case(tmp_path, monkeypatch)
    git = GitWorkspace(project)
    original = git.head()
    effective, _, _ = _refresh_project_spec(project, monkeypatch)
    git.run("branch", "wave/staging")
    revision_question = (
        f"Confirm which spec revision ({original[:7]} with C01-C06 only, or the corrective {effective[:7]} with C01-C12) "
        "is the authorized governing scope for task 4 acceptance, and record that binding before implementation proceeds."
    )
    if case == "compound":
        revision_question = f"Confirm which specification revision ({original[:7]} or {effective[:7]}) governs acceptance and choose the retention period."
    verified_proof = case.startswith("verified-proof-")
    old_recheck = case.startswith("verified-proof-rechecked")
    rephrased = case.startswith("verified-proof-rephrased")
    receipt_objection = case.startswith("verified-proof-receipt-objection")
    review_fact_again = old_recheck or rephrased or receipt_objection
    prior_verdict = "revise" if case.startswith("verified-proof-revise") else "needs-human-decision"
    if verified_proof:
        revision_question = (
            f"Confirm via the decision register (or an equivalent recorded, reviewed governance entry) whether PR #25 at {effective} "
            f"is a genuine, owner-approved correction to the #46 specification pin, since no local evidence currently corroborates it "
            f"while the original {original[:8]}... pin is independently corroborated elsewhere in the repo."
        )
    if rephrased or receipt_objection:
        revision_question = (
            f"Confirm whether PR #25 at {effective} is an authentic, owner-approved correction to governing specification "
            f"issue #46 that supersedes the frozen pin {original} recorded in the task contract"
            + (". This checkout holds no corroborating git history or decision-register record of PR #25, "
               "and the self-asserted correction file contains an authority_hash collision across the two distinct "
               "commits that undermines its own provenance claim." if receipt_objection else
               "; this checkout holds no corroborating record of that PR.")
        )
    if case == "verified-proof-receipt-objection-compound":
        revision_question = revision_question.split(". This checkout", 1)[0] + "; should scope expand to the release workflow?"
    owner_question = "Choose the retention period."
    if case in {"verified-proof-rechecked-mixed", "verified-proof-rephrased-mixed"}:
        owner_question = f"Choose the retention period for the change in PR #25 at {effective}."
    has_owner_decision = case in {
        "mixed", "mixed-advanced", "persisted-advance", "verified-proof-revise-mixed", "verified-proof-rechecked-mixed",
        "verified-proof-rephrased-mixed", "verified-proof-receipt-objection-mixed",
    }
    questions = [revision_question] + ([owner_question] if has_owner_decision else [])
    paraphrase = revision_question.replace("evidence currently corroborates", "evidence corroborates")
    prior_findings = (
        [{"kind": "unsupported-assumption", "summary": "Independently verify the exact Node runtime."}]
        if prior_verdict == "revise" else []
    )
    reviewer = tmp_path / "revision-reviewer.py"
    reviewer.write_text(
        "import hashlib, json, os, pathlib, subprocess, sys\n"
        "prompt = sys.stdin.read()\n"
        "files = list(pathlib.Path.cwd().glob('.stagemesh-approved-spec-*.json'))\n"
        "receipt = json.loads(files[0].read_bytes()) if files else None\n"
        "if receipt:\n"
        "    assert len(files) == 1 and files[0].name in prompt\n"
        "    proof = receipt['evidence']\n"
        "    assert receipt['receipt_digest'] == hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()\n"
        f"    assert proof['original_merge']['commit'] == {original!r}\n"
        f"    assert proof['current_spec_commit'] == {effective!r}\n"
        "    assert proof['verified_corrections'][-1]['pull_request'] == 25\n"
        "    assert proof['version'] == 2 and proof['configured_approval_identity_digest']\n"
        "    assert 'authority_hash' not in proof['original_merge'] and 'authority_hash' not in proof['verified_corrections'][-1]\n"
        f"    subprocess.run(['git','merge-base','--is-ancestor',{effective!r},'HEAD'], check=True)\n"
        "verified = 'Recheck the saved revision question' in prompt\n"
        "if verified:\n"
        "    assert 'Verified correction: PR #25' in prompt\n"
        f"    assert {effective!r} in prompt and {original!r} in prompt\n"
        f"    assert all(finding['summary'] in prompt for finding in {prior_findings!r})\n"
        f"    if {old_recheck!r} and os.getenv('STAGEMESH_TEST_PREVIOUS_RECHECK'):\n"
        f"        payload = {{'verdict':'needs-human-decision','findings':[],'required_decisions':{[paraphrase]!r}}}\n"
        f"    elif {review_fact_again!r} and 'StageMesh rejected the previous response' not in prompt:\n"
        f"        objection = {revision_question!r} if not {receipt_objection!r} else 'Should the owner accept ' + {effective!r} + '?'\n"
        f"        options = ['accept PR #25', 'keep previous pin ' + {original!r}]\n"
        "        payload = {'verdict':'needs-human-decision','findings':[],'required_decisions':[{'kind':'owner-decision','question':objection,'options':options}]}\n"
        f"        if {old_recheck!r}:\n"
        "            payload['required_decisions'] = [{'kind':'spec-correction-verification'}]\n"
        f"    elif {receipt_objection and has_owner_decision!r}:\n"
        f"        payload = {{'verdict':'needs-human-decision','findings':[],'required_decisions':{[{'kind': 'owner-decision', 'question': owner_question, 'options': ['30 days', '90 days']}]!r}}}\n"
        "    else:\n"
        "        payload = {'verdict':'accept','findings':[],'required_decisions':[]}\n"
        "else:\n"
        f"    payload = {{'verdict':{prior_verdict!r},'findings':{prior_findings!r},'required_decisions':{questions!r}}}\n"
        "    if receipt:\n"
        "        payload['required_decisions'] = [{'kind':'owner-decision','question':q,'options':['first','second']} for q in payload['required_decisions']]\n"
        "if receipt:\n"
        "    payload['spec_correction_receipt'] = receipt['receipt_digest']\n"
        "print(json.dumps(payload))\n",
        encoding="utf-8",
    )
    config_path = project / ".stagemesh" / "config.json"
    config = json.loads(config_path.read_bytes())
    config["providers"]["planner"]["command"] = shlex.join([sys.executable, str(_script(tmp_path)), "planner"])
    config["providers"]["challenger"]["command"] = shlex.join([sys.executable, str(reviewer)])
    alternate_reviewer = tmp_path / "revision-alternate-reviewer.py"
    alternate_reviewer.write_bytes(reviewer.read_bytes())
    config["providers"]["reviewer"]["command"] = shlex.join([sys.executable, str(alternate_reviewer)])
    use_window = prior_verdict == "revise" or review_fact_again
    if use_window:
        config["integration_ref"] = "refs/heads/main"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    verify = execution.approved_project_spec

    def legacy_handoff(*args, **kwargs):
        return replace(verify(*args, **kwargs), handoff="", correction_receipt=None)

    def legacy_receipt(*args, **kwargs):
        return replace(verify(*args, **kwargs), correction_receipt=None)

    record = execution._record_receipt

    def obsolete_typed_receipt(*args, **kwargs):
        if args[1] == CHALLENGER_RECEIPT:
            kwargs.update(correction_recheck_protocol=2, approval_evidence_digest="c" * 64, rechecked_challenge_digest="d" * 64)
        return record(*args, **kwargs)

    with monkeypatch.context() as old:
        if verified_proof:
            old.setattr(execution, "_verified_correction_answers", lambda *_args: False)
            old.setattr(execution, "approved_project_spec", legacy_receipt)
            if receipt_objection:
                old.setattr(execution, "_record_receipt", obsolete_typed_receipt)
        elif case == "already-reviewed":
            old.setattr(execution, "approved_project_spec", legacy_receipt)
        else:
            old.setattr(execution, "approved_project_spec", legacy_handoff)
        _, prior = _run(project, "--task", "4", "--max-steps", "1")
    assert prior["stop_reason"] == "REFUSED:planning_gate", prior
    previous = load_planning_challenge(project, "4")
    assert previous["verdict"] == prior_verdict
    assert previous["required_decisions"] == questions
    if old_recheck:
        original_match = execution._verified_correction_answers
        record = execution._record_receipt

        def record_legacy_recheck(*args, **kwargs):
            kwargs.pop("correction_recheck_protocol", None)
            return record(*args, **kwargs)

        with monkeypatch.context() as old:
            old.setenv("STAGEMESH_TEST_PREVIOUS_RECHECK", "1")
            old.setattr(execution, "approved_project_spec", legacy_receipt)
            old.setattr(execution, "_verified_correction_answers", lambda question, spec: (
                question == revision_question and original_match(question, spec)
            ))
            old.setattr(execution, "_record_receipt", record_legacy_recheck)
            _, prior = _run(project, "--task", "4", "--max-steps", "1")
        assert prior["stop_reason"] == "REFUSED:planning_gate", prior
        previous = load_planning_challenge(project, "4")
        assert previous["required_decisions"] == ([owner_question] if has_owner_decision else []) + [paraphrase]
    staging = effective
    if case in {"mixed-advanced", "persisted-advance"}:
        git.run("switch", "--detach", STAGING_REF)
        (project / "unrelated.md").write_text("Unrelated staging progress\n", encoding="utf-8")
        git.run("add", "unrelated.md")
        git.run("commit", "-m", "Advance staging for a different task")
        staging = git.head()
        git.run("update-ref", STAGING_REF, staging, effective)
        git.run("switch", "main")
    config = load_config(project)
    db = project / ".stagemesh" / "stagemesh.sqlite3"
    with contextlib.closing(Store(db)) as store:
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        if verified_proof:
            assert planning_execution_receipts(store, "4")["challenger"]["spec_handoff_digest"]
        if old_recheck:
            before_upgrade = planning_execution_receipts(store, "4")["challenger"]
            assert before_upgrade["rechecked_challenge_digest"] and not before_upgrade.get("correction_recheck_protocol")
        if case == "persisted-advance":
            store.advance_task_baseline("4", staging, {"task_id": "4", "new_baseline": staging})
        selected, skipped = planned_selection(store, WindowOptions(), project, config=config, base_ref="refs/heads/main")
        if case in {"already-reviewed", "compound", "persisted-advance", "verified-proof-receipt-objection-compound"}:
            assert not selected
            assert revision_question in skipped["4"]
            if case == "persisted-advance":
                _, result = _run(project, "--task", "4", "--max-steps", "1")
                assert "still open after an unrelated baseline advance" in result["message"], result
                assert load_planning_challenge(project, "4") == previous
            return
        assert selected == ["4"], skipped
        if use_window:
            capsys.readouterr()
            cli_module.main(["--project", str(project), "run-window", "--plan", "--pr-only", "--no-progress", "--json"])
            preview = json.loads(capsys.readouterr().out)
            assert preview["would_run"] == ["4"], json.dumps(preview, indent=2)
        if case == "interrupted":
            def interrupted_publish(*args):
                raise PlanningExecutionError("planning_artifact_publish_failed", "interrupted after recording the recheck")

            with monkeypatch.context() as crash:
                crash.setattr(execution, "_publish_rechecked_challenge", interrupted_publish)
                _, result = _run(project, "--task", "4", "--max-steps", "1")
            assert "interrupted after recording the recheck" in result["message"], result
            assert load_planning_challenge(project, "4") == previous

        if case == "mixed-advanced" or use_window:
            advances: list[str] = []

            def run_child(task_id, max_steps):
                code, result = _run(project, "--task", task_id, "--max-steps", str(max_steps))
                return RunResult(result["stop_reason"], result["message"], code)

            report = run_window(
                store, project, config, WindowOptions(max_tasks=1, max_steps_per_task=1),
                WaveHooks(
                    run_child, advances.append,
                    target_sha=lambda: staging,
                    is_ancestor=lambda old, new: git.run("merge-base", "--is-ancestor", old, new, check=False).returncode == 0,
                    repo_state=lambda: RepoState(main_ref="main", main_sha=effective, origin_sha=effective, relation="in_sync"),
                    main_sha=lambda: effective,
                ),
                base_ref="refs/heads/main", staging_ref=STAGING_REF, runtime=RuntimeFreshness(running_from="source"),
                list_prs=lambda _project: [], live_baseline=Check("repo", True, "fixture main is current", revision=effective),
            )
            assert report.selected == ["4"] and not advances, report.to_dict()
            assert store.task_baseline("4") == effective
        else:
            def unavailable(*_args, **_kwargs):
                raise PlanningExecutionError("planning_roles_unavailable", "the challenger is offline after restart")

            with monkeypatch.context() as resumed:
                if case == "interrupted":
                    resumed.setattr(execution, "_planning_candidates", unavailable)
                    assert planned_selection(store, WindowOptions(), project, config=config, base_ref="refs/heads/main")[0] == ["4"]
                _run(project, "--task", "4", "--max-steps", "1")
        saved = load_planning_challenge(project, "4")
        assert saved["required_decisions"] == ([owner_question] if has_owner_decision else [])
        assert saved["verdict"] == ("needs-human-decision" if has_owner_decision else "accept")
        receipts = [json.loads(row["payload"]) for row in store.task_audit_events(CHALLENGER_RECEIPT, "4")]
        previous_digest = freeze_planning_challenge(previous).digest
        upgrade, = [receipt for receipt in receipts if receipt.get("rechecked_challenge_digest") == previous_digest]
        assert upgrade["spec_handoff_digest"]
        if review_fact_again:
            assert upgrade["correction_recheck_protocol"] == 3 and upgrade["approval_evidence_digest"]
            assert upgrade["provider"] == "reviewer"
        if review_fact_again:
            assert len(list(store.task_audit_events("planning.provider_output_retry", "4"))) == 1
        count = 2 + int(old_recheck)
        assert len(receipts) == count
        history = project / ".stagemesh" / "planning" / "history"
        assert previous in [json.loads(file.read_bytes()) for file in history.glob("*.previous.json")]
        if case in {"mixed", "verified-proof-revise-mixed", "verified-proof-rechecked-mixed", "verified-proof-rephrased-mixed", "verified-proof-receipt-objection-mixed"}:
            _, result = _run(project, "--task", "4", "--max-steps", "1")
            assert result["stop_reason"] == "REFUSED:planning_gate", result
            assert owner_question in result["message"]
            assert revision_question not in result["message"] and paraphrase not in result["message"]
            assert len(list(store.task_audit_events(CHALLENGER_RECEIPT, "4"))) == count


def test_governed_approved_spec_binds_same_pin_source_updates_and_rejects_scope_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, source = _project_spec_case(tmp_path, monkeypatch)
    config = load_config(project)
    baseline = GitWorkspace(project).head()
    with contextlib.closing(Store(project / ".stagemesh" / "stagemesh.sqlite3")) as store:
        store.migrate()
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        contract = bind_task_contract(store, project, "4", baseline).contract
        original = project_spec_module.approved_project_spec(store, project, "4", contract, baseline, config)
        original_issue = source.tasks[0]
        source.tasks[0] = replace(original_issue, body=original_issue.body + "\n\n## Outcome\nInclude an approved scenario.")
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        updated = project_spec_module.approved_project_spec(store, project, "4", contract, baseline, config)
        assert updated.digest != original.digest
        assert "Include an approved scenario." in updated.prompt
        with pytest.raises(project_spec_module.ApprovedProjectSpecError, match="documents outside"):
            project_spec_module.approved_project_spec(
                store, project, "4", replace(contract, spec_refs=("README.md",)), baseline, config,
            )
        source.tasks[0] = replace(original_issue, body=original_issue.body + "\n\n## Allowed files\n- `src/tool.py`")
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        with pytest.raises(project_spec_module.ApprovedProjectSpecError, match="explicit file scope"):
            project_spec_module.approved_project_spec(store, project, "4", contract, baseline, config)


@pytest.mark.parametrize("bulk_refresh", [False, True])
def test_governed_approved_spec_preview_can_use_an_unwritten_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, bulk_refresh: bool,
) -> None:
    project, source = _project_spec_case(tmp_path, monkeypatch)
    if bulk_refresh:
        source.tasks[0] = replace(source.tasks[0], body=source.tasks[0].body + "\n\n## Allowed files\n- README.md")
        _refresh_project_spec(
            project, monkeypatch, bulk=True,
            extra_spec=(
                "\n~~~stagemesh-required-tests\n"
                + json.dumps({"implementation_issue": 4, "required_tests": [
                    {"name": "focused", "command": [sys.executable, "-c", "pass"]},
                ]}) + "\n~~~\n"
            ),
        )
    contract = project / ".stagemesh" / "contracts" / "4.json"
    contract.unlink()
    if not bulk_refresh:
        (project / "package.json").write_text('{"scripts": {"test": "node --test"}}', encoding="utf-8")
    config_path = project / ".stagemesh" / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["integration_ref"] = "refs/heads/main"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr("stagemesh.run_window._remote_baseline", lambda *_args, **_kwargs: GitWorkspace(project).head())
    assert cli_module.main(["--project", str(project), "config", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["planning_gate"]["plan_approval"] == "approved-spec"
    cli_module.main(["--project", str(project), "run-window", "--plan", "--pr-only", "--no-progress", "--tasks", "4", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert report["would_run"] == ["4"], report
    assert not contract.exists()
    assert not (project / ".stagemesh" / "stagemesh.sqlite3").exists()
    if bulk_refresh:
        config["integration_ref"] = STAGING_REF
        config_path.write_text(json.dumps(config), encoding="utf-8")
        GitWorkspace(project).run("branch", "wave/staging")
        cli_module.main(["--project", str(project), "run-ready", "--task", "4", "--max-steps", "1", "--json"])
        result = json.loads(capsys.readouterr().out)
        assert result["auto_plan"]["occurred"], result
        with contextlib.closing(Store(project / ".stagemesh" / "stagemesh.sqlite3")) as store:
            binding = json.loads(store.task_contract("4")["canonical_json"])
            assert [check["name"] for check in binding["required_tests"]] == ["focused"]


@pytest.mark.parametrize("withdraw", [False, True])
def test_governed_approved_spec_checks_survive_source_refresh_or_hold_on_withdrawal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, withdraw: bool,
) -> None:
    from stagemesh import auto_plan as auto_plan_module
    from stagemesh.auto_plan import create_contract, refresh_source_contract

    def declaration(*names: str) -> str:
        checks = [{"name": name, "command": [sys.executable, "-c", "pass"]} for name in names]
        return "\n~~~stagemesh-required-tests\n" + json.dumps({"implementation_issue": 4, "required_tests": checks}) + "\n~~~\n"

    original = "ghp_fixture_check"
    project, source = _project_spec_case(tmp_path, monkeypatch, extra_spec=declaration(original))
    source.tasks[0] = replace(source.tasks[0], body=source.tasks[0].body + "\n\n## Allowed files\n- README.md")
    (project / ".stagemesh" / "contracts" / "4.json").unlink()
    git = GitWorkspace(project)
    config = load_config(project)
    with contextlib.closing(Store(project / ".stagemesh" / "stagemesh.sqlite3")) as store:
        store.migrate()
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        if withdraw:
            audit = auto_plan_module.record_audit

            def interrupted_after_publish(store, event, payload):
                if event == "contract.auto_generated":
                    raise OSError("stop after publishing the generated file")
                return audit(store, event, payload)

            with monkeypatch.context() as crash:
                crash.setattr(auto_plan_module, "record_audit", interrupted_after_publish)
                with pytest.raises(OSError, match="stop after publishing"):
                    create_contract(store, project, "4")
            assert not list(store.task_audit_events("contract.auto_generated", "4"))
            assert len(list(store.task_audit_events("contract.approved_tests_prepared", "4"))) == 1
        else:
            create_contract(store, project, "4")
        bound = bind_task_contract(store, project, "4", git.head()).contract
        assert [check.name for check in bound.required_tests] == [original]
        revision, _, _ = _refresh_project_spec(
            project, monkeypatch, extra_spec="" if withdraw else declaration(original, "new focused"),
        )
        source.tasks[0] = replace(source.tasks[0], body=source.tasks[0].body + "\n\nCheck documentation examples.")
        cli_module._sync_all_sources(store, project, config, None, integration_ref="refs/heads/main")
        assert refresh_source_contract(store, project, "4")
        refreshed = bind_task_contract(store, project, "4", git.head()).contract
        assert [check.name for check in refreshed.required_tests] == [original]
        assert refreshed.allowed_files == bound.allowed_files
        effective = project_spec_module.approved_project_spec(store, project, "4", refreshed, revision, config)
        if withdraw:
            with pytest.raises(project_spec_module.ApprovedProjectSpecError, match=f"withdrew previously bound checks: {original}"):
                project_spec_module.require_current_test_authority(store, "4", refreshed, effective)
        else:
            project_spec_module.require_current_test_authority(store, "4", refreshed, effective)
            assert [check.name for check in effective.required_tests] == [original, "new focused"]


def test_governed_approved_spec_cannot_publish_through_alternate_delivery(tmp_path: Path, monkeypatch, capsys) -> None:
    project, _ = _project_spec_case(tmp_path, monkeypatch)
    code = cli_module.main(["--project", str(project), "autonomy", "deliver", "--task", "4"])
    assert code == 2
    assert "use stagemesh run-window --pr-only" in capsys.readouterr().out


@pytest.mark.parametrize("withdraw", [False, True])
def test_governed_approved_checks_recheck_authority_on_validation_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, withdraw: bool,
) -> None:
    from stagemesh.coordinator import Coordinator
    from stagemesh.domain import EvidenceStatus
    from stagemesh.integration import Integrator
    from stagemesh.validation import Validator
    from stagemesh.window_journal import record_task_context

    marker = tmp_path / "approved-test-ran"
    declaration = {"implementation_issue": 4, "required_tests": [{
        "name": "focused", "command": [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
    }]}
    project, _ = _project_spec_case(
        tmp_path, monkeypatch, extra_spec="\n~~~stagemesh-required-tests\n" + json.dumps(declaration) + "\n~~~\n",
    )
    git = GitWorkspace(project)
    baseline = git.head()
    git.run("branch", "wave/staging")
    config_path = project / ".stagemesh" / "config.json"
    settings = json.loads(config_path.read_text(encoding="utf-8"))
    settings["integration_ref"] = "refs/heads/main"
    config_path.write_text(json.dumps(settings), encoding="utf-8")
    git.run("switch", "-c", "implementation")
    (project / "README.md").write_text("delivered\n", encoding="utf-8")
    git.run("add", "README.md")
    git.run("commit", "-m", "Implement the approved change")
    candidate = git.head()
    git.run("switch", "main")
    db = project / ".stagemesh" / "stagemesh.sqlite3"
    with contextlib.closing(Store(db)) as store:
        store.migrate()
        config = load_config(project)
        cli_module._sync_all_sources(store, project, config, None)
        store.set_task_baseline("4", baseline)
        bound = bind_task_contract(store, project, "4", baseline)
        spec = project_spec_module.approved_project_spec(store, project, "4", bound.contract, baseline, config)
        from stagemesh.planning_execution import _bind_spec_tests

        _bind_spec_tests(store, project, "4", spec, bound.contract, bound.digest, bound.canonical_json, baseline)
    if not withdraw:
        assert cli_module.main([
            "--project", str(project), "adopt-candidate", "--task", "4", "--sha", candidate, "--validate", "--json",
        ]) == 0
        assert json.loads(capsys.readouterr().out)["validation"] == "PASSED"
        assert marker.is_file()
        return

    revised, _, _ = _refresh_project_spec(project, monkeypatch)
    git.run("update-ref", STAGING_REF, revised, baseline)
    git.run("switch", "-c", "before-spec-refresh", baseline)
    git.run("update-ref", "refs/heads/main", baseline, revised)
    with contextlib.closing(Store(db)) as store:
        cli_module._sync_all_sources(store, project, config, None)
        store.add_candidate("4", candidate, "test-implementation", True)
        coordinator = Coordinator(store, project, integrator=Integrator(integration_ref=STAGING_REF))
        assert coordinator.validator.validate(store, "4", candidate, project) is EvidenceStatus.FAILED
        record_task_context(store, "fixture-window", "4", {"integration_mode": "pr", "integration_ref": STAGING_REF})
        for i in range(201):
            record_task_context(store, "unrelated-window", str(i + 100), {"integration_mode": "pr"})
        assert Validator().validate(store, "4", candidate, project) is EvidenceStatus.FAILED
        rows = store.conn.execute("SELECT payload FROM evidence WHERE kind='VALIDATION'").fetchall()
        assert len(rows) == 2
        for row in rows:
            assert "specification documents changed on the current PR base or staging ref" in json.loads(row[0])["findings"][0]["message"]
    assert not marker.exists()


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
