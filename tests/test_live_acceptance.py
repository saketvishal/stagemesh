from __future__ import annotations

import json
import subprocess
import urllib.error
from contextlib import closing
from pathlib import Path

import pytest

from scripts import project_local_acceptance
from scripts.live_acceptance import live_acceptance_checks, provider_execution_status
from stagemesh.ci import default_gate_commands
from stagemesh.cli import main as cli_main
from stagemesh.domain import ExecutionKind, ExecutionStatus
from stagemesh.e2e_acceptance import END_TO_END_REQUIREMENTS, end_to_end_acceptance, project_development_journey
from stagemesh.external_evidence import record_external_evidence
from stagemesh.final_report import candidate_sha, render_final_report
from stagemesh.persistence import Store
from stagemesh.provider_operations import (
    DispatchIntent,
    OperationInputs,
    bind_process,
    cancel_unstarted,
    finish_attempt,
    reserve_attempt,
)
from stagemesh.qualification import qualification_commands
from stagemesh.release_readiness import release_readiness, write_release_readiness
from stagemesh.review_identity import command_snapshot


def _store(root: Path) -> Store:
    runtime = root / ".stagemesh"
    store = Store(runtime / "stagemesh.sqlite3")
    store.migrate()
    store.upsert_task("live proof", source_id="T-1")
    return store


def test_provider_execution_status_is_not_proven_without_store(tmp_path: Path) -> None:
    assert provider_execution_status(tmp_path, "codex") == "NOT_PROVEN"


@pytest.mark.parametrize("outcome", [ExecutionStatus.FAILED, ExecutionStatus.SUCCEEDED])
def test_provider_execution_status_rejects_completion_without_launch(tmp_path: Path, outcome: ExecutionStatus) -> None:
    store = _store(tmp_path)
    try:
        execution_id = store.start_execution(
            task_id="T-1",
            claim_id=None,
            kind=ExecutionKind.IMPLEMENTATION,
            actor="codex",
        )
        store.finish_execution(execution_id, outcome)
    finally:
        store.close()

    assert provider_execution_status(tmp_path, "codex") == "NOT_PROVEN"


def _reserve_provider_operation(store: Store, role: str, provider: str = "codex") -> DispatchIntent:
    inputs = OperationInputs(
        task_id="T-1", repository="owner/project", baseline_sha="a" * 40, contract_digest="b" * 64,
        workload_digest="c" * 64, role=role, candidate_sha=None, plan_digest=None, challenge_digest=None,
        approval_digest=None,
    )
    return reserve_attempt(
        store, inputs, claim_id=None, command=command_snapshot(provider, ["codex", "--synthetic-fixture"]),
    )


def test_provider_execution_status_rejects_durable_no_start_receipt(tmp_path: Path) -> None:
    with closing(_store(tmp_path)) as store:
        intent = _reserve_provider_operation(store, "IMPLEMENT")
        cancel_unstarted(store, intent, result="provider_unavailable")

    assert provider_execution_status(tmp_path, "codex") == "NOT_PROVEN"


@pytest.mark.parametrize("kind", [ExecutionKind.IMPLEMENTATION, ExecutionKind.REVIEW])
def test_provider_execution_status_distinguishes_child_and_review_owner(tmp_path: Path, kind: ExecutionKind) -> None:
    with closing(_store(tmp_path)) as store:
        execution_id = store.start_execution(
            task_id="T-1", claim_id=None, kind=kind, actor="codex", pid=1234,
            process_create_time=123.0, boot_id="fixture-boot", executable="/fixture/recorded-process",
        )
        store.finish_execution(execution_id, ExecutionStatus.FAILED, result="fixture-failure")

    expected = "PROVEN" if kind == ExecutionKind.IMPLEMENTATION else "NOT_PROVEN"
    assert provider_execution_status(tmp_path, "codex") == expected


def test_provider_execution_status_requires_launch_receipt_for_recovery_setup_actor_collision(tmp_path: Path) -> None:
    provider = "fixture:tool-recovery-setup"
    with closing(_store(tmp_path)) as store:
        execution_id = store.start_execution(
            task_id="T-1", claim_id=None, kind=ExecutionKind.IMPLEMENTATION, actor=provider, pid=1234,
            process_create_time=123.0, boot_id="fixture-boot", executable="/fixture/owner",
        )
        store.finish_execution(execution_id, ExecutionStatus.FAILED, result="tool_recovery_setup_not_started")
        assert provider_execution_status(tmp_path, provider) == "NOT_PROVEN"

        intent = _reserve_provider_operation(store, "IMPLEMENT", provider)
        bind_process(store, intent, pid=1235, process_create_time=124.0, boot_id="fixture-boot", executable="/fixture/child")
        finish_attempt(store, intent, ExecutionStatus.SUCCEEDED)

    assert provider_execution_status(tmp_path, provider) == "PROVEN"


@pytest.mark.parametrize("role", ["IMPLEMENT", "REVIEW_NORMAL", "REVIEW_ADVERSE"])
@pytest.mark.parametrize("outcome", [ExecutionStatus.FAILED, ExecutionStatus.SUCCEEDED])
def test_provider_execution_status_accepts_bound_terminal_child(
    tmp_path: Path, role: str, outcome: ExecutionStatus,
) -> None:
    with closing(_store(tmp_path)) as store:
        intent = _reserve_provider_operation(store, role)
        bind_process(store, intent, pid=1234, process_create_time=123.0, boot_id="fixture-boot", executable="/fixture/child")
        assert provider_execution_status(tmp_path, "codex") == "NOT_PROVEN"
        finish_attempt(store, intent, outcome)

    assert provider_execution_status(tmp_path, "CODEX") == "PROVEN"


def test_provider_execution_status_ignores_non_provider_stage(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        execution_id = store.start_execution(
            task_id="T-1",
            claim_id=None,
            kind=ExecutionKind.VALIDATION,
            actor="codex",
        )
        store.finish_execution(execution_id, ExecutionStatus.SUCCEEDED)
    finally:
        store.close()

    assert provider_execution_status(tmp_path, "codex") == "NOT_PROVEN"


def test_live_acceptance_reports_github_transport_failure_as_unknown(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("STAGEMESH_GITHUB_TOKEN", "synthetic-test-token")
    runtime = tmp_path / ".stagemesh"
    runtime.mkdir()
    (runtime / "config.json").write_text(
        json.dumps({"github": {"owner": "example", "repo": "project"}}),
        encoding="utf-8",
    )

    def unavailable(_client) -> None:
        raise urllib.error.URLError("SENSITIVE_MARKER")

    monkeypatch.setattr("scripts.live_acceptance.GitHubClient.list_open_issues", unavailable)
    monkeypatch.setattr("scripts.live_acceptance.adapters_from_config", lambda _config: [])

    assert live_acceptance_checks(tmp_path) == [
        {"name": "github", "status": "UNKNOWN"},
        {"name": "github:sync", "status": "NOT_PROVEN"},
    ]


def test_release_qualification_has_one_authoritative_gate_manifest() -> None:
    assert default_gate_commands(False) == qualification_commands(False)
    assert default_gate_commands(True) == qualification_commands(True)
    names = [name for name, _command in qualification_commands(True)]
    assert len(names) == len(set(names))
    assert names[-3:] == [
        "acceptance",
        "project_local_acceptance",
        "development_journey_acceptance",
    ]


def test_end_to_end_proof_requires_a_current_clean_executable_receipt() -> None:
    missing = end_to_end_acceptance()
    assert missing["status"] == "INCOMPLETE" and missing["proven"] == 0
    steps = [
        {"step": row["step"], "status": "PASS", "evidence": f"step {row['step']}"}
        for row in missing["steps"]
    ]
    receipt = {
        "schema_version": 1,
        "candidate_sha": "abc1234",
        "source_dirty": False,
        "status": "PASS",
        "steps": steps,
    }
    complete = end_to_end_acceptance(receipt, "abc1234")
    assert complete["status"] == "COMPLETE" and complete["proven"] == complete["total"] == 18
    assert end_to_end_acceptance(receipt, "def5678")["status"] == "INCOMPLETE"
    assert end_to_end_acceptance({**receipt, "source_dirty": True}, "abc1234")["status"] == "INCOMPLETE"
    assert end_to_end_acceptance({**receipt, "status": "FAIL"}, "abc1234")["status"] == "INCOMPLETE"
    no_evidence = {**receipt, "steps": [{**steps[0], "evidence": ""}, *steps[1:]]}
    assert end_to_end_acceptance(no_evidence, "abc1234")["status"] == "INCOMPLETE"


def test_project_local_workflow_qualification_rejects_commented_regression(tmp_path: Path, monkeypatch) -> None:
    workflow_dir = tmp_path / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    source_dir = project_local_acceptance.ROOT / ".github" / "workflows"
    for name in ("autonomy.yml", "ci.yml"):
        (workflow_dir / name).write_text((source_dir / name).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(project_local_acceptance, "ROOT", tmp_path)
    project_local_acceptance.assert_project_local_workflows()

    ci = workflow_dir / "ci.yml"
    command = ".stagemesh/tooling/venv/bin/python scripts/run_regression.py"
    ci.write_text(ci.read_text(encoding="utf-8").replace(command, f"# {command}"), encoding="utf-8")
    with pytest.raises(AssertionError, match="Linux CI must run regression"):
        project_local_acceptance.assert_project_local_workflows()


def test_storeless_final_report_recomputes_audit_for_current_head(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    commit = [
        "git", "-c", "user.name=Qualification Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "--no-gpg-sign", "-qm",
    ]
    subprocess.run([*commit, "recorded candidate"], cwd=tmp_path, check=True)
    recorded = candidate_sha(tmp_path)
    runtime = tmp_path / ".stagemesh"
    receipt = runtime / "reports" / "qualification" / "development-journey.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({
        "schema_version": 1, "candidate_sha": recorded, "source_dirty": False, "status": "PASS",
        "steps": [{"step": row.step, "status": "PASS", "evidence": row.requirement} for row in END_TO_END_REQUIREMENTS],
    }), encoding="utf-8")
    from stagemesh.acceptance_matrix import write_acceptance_matrix
    from stagemesh.completion_audit import write_completion_audit

    write_acceptance_matrix(runtime / "acceptance-matrix.json", root=tmp_path, candidate_sha=recorded)
    write_completion_audit(runtime / "completion-audit.json", root=tmp_path, candidate_sha=recorded)
    assert f"candidate={recorded} (4/16 requirements proven)" in render_final_report(tmp_path)

    subprocess.run([*commit, "current candidate"], cwd=tmp_path, check=True)
    current = candidate_sha(tmp_path)
    report = render_final_report(tmp_path)
    assert f"candidate={current} (0/16 requirements proven)" in report
    assert f"candidate={current} (0/16 rows proven)" in report


def test_candidate_reports_use_the_current_canonical_journey_receipt(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    commit = [
        "git", "-c", "user.name=Qualification Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "--no-gpg-sign", "-qm",
    ]
    subprocess.run([*commit, "previous candidate"], cwd=tmp_path, check=True)
    previous = candidate_sha(tmp_path)
    subprocess.run([*commit, "current candidate"], cwd=tmp_path, check=True)
    current = candidate_sha(tmp_path)
    receipt_path = tmp_path / ".stagemesh" / "reports" / "qualification" / "development-journey.json"
    receipt_path.parent.mkdir(parents=True)
    projection = tmp_path / ".stagemesh" / "end-to-end-acceptance.json"
    projection.write_text(json.dumps({"status": "COMPLETE", "proven": 18, "total": 18}), encoding="utf-8")
    incomplete = "end-to-end acceptance status: INCOMPLETE (0/18 steps proven)"
    assert incomplete in render_final_report(tmp_path)
    monkeypatch.chdir(tmp_path)

    def audit() -> dict:
        assert cli_main(["--project", str(tmp_path), "completion-audit", "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    def proven_requirements(data: dict) -> set[str]:
        return {row["requirement"] for row in data["items"] if row["status"] == "PROVEN"}

    assert proven_requirements(audit()) == set()

    receipt = {
        "schema_version": 1,
        "candidate_sha": current,
        "source_dirty": False,
        "status": "PASS",
        "steps": [
            {"step": row.step, "status": "PASS", "evidence": row.requirement}
            for row in END_TO_END_REQUIREMENTS
        ],
    }
    steps = receipt["steps"]
    for invalid in (
        json.dumps({**receipt, "candidate_sha": previous}),
        json.dumps({**receipt, "source_dirty": True}),
        json.dumps({**receipt, "schema_version": True}),
        json.dumps({**receipt, "status": "FAIL"}),
        json.dumps({"status": "PASS"}),
        json.dumps({**receipt, "steps": [*steps, {**steps[0], "status": "FAIL"}]}),
        json.dumps({**receipt, "steps": [{**steps[0], "step": True}, *steps[1:]]}),
        json.dumps(receipt).replace('"status": "PASS"', '"status": "FAIL", "status": "PASS"', 1),
    ):
        receipt_path.write_text(invalid, encoding="utf-8")
        assert incomplete in render_final_report(tmp_path)
        assert proven_requirements(audit()) == set()

    receipt_path.write_text(json.dumps({**receipt, "steps": steps[:-1]}), encoding="utf-8")
    assert proven_requirements(audit()) == set()

    projection.unlink()
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    assert "end-to-end acceptance status: COMPLETE (18/18 steps proven)" in render_final_report(tmp_path)
    completion = audit()
    assert completion["complete"] is False
    assert proven_requirements(completion) == {
        "install StageMesh", "initialize a synthetic project", "restart/recovery invariants",
        "exact-SHA validation and review model",
    }
    assert all(current in row["evidence"] and "scripted" in row["evidence"] for row in completion["items"] if row["status"] == "PROVEN")
    assert cli_main(["--project", str(tmp_path), "acceptance-matrix", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["proven"] == 4
    with closing(_store(tmp_path)) as store:
        assert f"completion audit status: complete=False candidate={current} (4/16" in render_final_report(tmp_path, store)

    monkeypatch.setattr("stagemesh.release_readiness.qualification_commands", lambda _include: [])
    assert release_readiness(tmp_path, candidate_sha=current)["overall_status"] == "BLOCKED_ON_EXTERNAL_EVIDENCE"
    assert release_readiness(tmp_path)["overall_status"] == "BLOCKED_ON_EXTERNAL_EVIDENCE"
    readiness_file = tmp_path / "readiness.json"
    write_release_readiness(tmp_path, readiness_file)
    assert json.loads(readiness_file.read_text(encoding="utf-8"))["local_status"] == "PASS"
    with closing(_store(tmp_path)) as store:
        for kind in ("hosted-ci", "live-github", "live-provider", "postgres"):
            record_external_evidence(store, kind, "PASS", f"https://example.invalid/{kind}", previous)
        readiness = release_readiness(tmp_path, store=store)
        assert readiness["overall_status"] == "BLOCKED_ON_EXTERNAL_EVIDENCE"
        assert len(readiness["external_gaps"]) == 4
        assert not any(row["candidate_match"] for row in readiness["external_evidence"])
        record_external_evidence(store, "hosted-ci", "PASS", "https://example.invalid/current", current)
        readiness = release_readiness(tmp_path, store=store)
        assert len(readiness["external_gaps"]) == 3
        assert [row["candidate_sha"] for row in readiness["external_evidence"] if row["candidate_match"]] == [current]
        assert release_readiness(tmp_path, store=store, run_checks=False)["overall_status"] == "PASS"
    assert release_readiness(tmp_path, candidate_sha=previous)["local_status"] == "FAIL"
    receipt_path.write_text(json.dumps({**receipt, "candidate_sha": previous}), encoding="utf-8")
    assert release_readiness(tmp_path)["local_status"] == "FAIL"
    short = current[:12]
    receipt_path.write_text(json.dumps({**receipt, "candidate_sha": short}), encoding="utf-8")
    assert end_to_end_acceptance(receipt_path, short)["status"] == "COMPLETE"
    assert project_development_journey(tmp_path, short)["status"] == "INCOMPLETE"
    assert release_readiness(tmp_path, candidate_sha=short)["local_status"] == "FAIL"
