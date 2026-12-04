from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_bounded_execution import SLEEPER, TASK, _running_execution, _setup
from test_workload_preflight import _full_fixture

import stagemesh.cli as cli_module
from stagemesh.attribution import attribution_for_worker
from stagemesh.contract_binding import bind_task_contract
from stagemesh.coordinator import TargetSelection
from stagemesh.diagnosis import DiagnosisPolicy
from stagemesh.domain import EvidenceStatus, ExecutionKind, ExecutionStatus, Stage, TaskStatus
from stagemesh.execution import ExecutionResult, Executor
from stagemesh.git import GitWorkspace
from stagemesh.persistence import Store
from stagemesh.process_identity import popen_identity
from stagemesh.review import Reviewer, ReviewFinding
from stagemesh.run_ready import run_ready
from stagemesh.validation import Validator
from stagemesh.workspace_guard import (
    EXTERNAL_WORKSPACE_MUTATION,
    WorkspaceMutation,
    owned_workspace,
)
from stagemesh.workspaces import record_task_baseline

FAKE_CONTRACT = {
    "objective": "fake task",
    "allowed_files": ["stagemesh-task-*.txt"],
    "required_tests": [{"name": "smoke", "command": [sys.executable, "-c", "pass"]}],
}
_BASE_REPO: Path | None = None


@pytest.fixture(scope="module", autouse=True)
def _base_repo(tmp_path_factory: pytest.TempPathFactory):
    """Build the identical synthetic base once; every test still gets a private copy."""
    global _BASE_REPO
    project = tmp_path_factory.mktemp("run-ready-base") / "repo"
    project.mkdir()
    git = GitWorkspace(project)
    git.init_if_needed()
    git.run("config", "user.email", "test@example.invalid")
    git.run("config", "user.name", "StageMesh Test")
    (project / "README.md").write_text("base\n", encoding="utf-8")
    git.commit_all("base")
    _BASE_REPO = project
    try:
        yield
    finally:
        _BASE_REPO = None


@pytest.fixture(autouse=True)
def _skip_irrelevant_github_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """These synthetic repos have no remote; GitHub discovery is tested separately."""
    monkeypatch.setattr("stagemesh.config.detect_github_repository", lambda _project: None)


def _project(
    tmp_path: Path,
    task_ids: list[str],
    contracts: list[str] | None = None,
    labels: dict[str, list[str]] | None = None,
    config: dict | None = None,
    dependencies: dict[str, list[str]] | None = None,
) -> Path:
    project = tmp_path / "repo"
    if _BASE_REPO is None:
        # Other test modules import this helper without activating this
        # module's fixture, so retain the standalone construction path.
        project.mkdir(parents=True)
        git = GitWorkspace(project)
        git.init_if_needed()
        git.run("config", "user.email", "test@example.invalid")
        git.run("config", "user.name", "StageMesh Test")
        (project / "README.md").write_text("base\n", encoding="utf-8")
        git.commit_all("base")
    else:
        shutil.copytree(_BASE_REPO, project)
    git = GitWorkspace(project)
    runtime = project / ".stagemesh"
    (runtime / "contracts").mkdir(parents=True)
    backlog = {
        "objective": "o",
        "tasks": [
            {
                "id": t,
                "title": f"task {t}",
                "eligible": True,
                "state": "OPEN",
                "labels": (labels or {}).get(t, []),
                "dependencies": (dependencies or {}).get(t, []),
            }
            for t in task_ids
        ],
    }
    if config is not None:
        (runtime / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (runtime / "backlog.json").write_text(json.dumps(backlog), encoding="utf-8")
    for task_id in task_ids if contracts is None else contracts:
        (runtime / "contracts" / f"{task_id}.json").write_text(json.dumps(FAKE_CONTRACT), encoding="utf-8")
    return project


def _run(project: Path, *argv: str) -> tuple[int, dict]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "run-ready", "--dry-run", "--json", *argv])
    return code, json.loads(out.getvalue())


@pytest.mark.parametrize("gate_passes", [True, False])
def test_retained_stage_child_runs_only_bound_gate_and_holds_exact_failure(tmp_path, monkeypatch, gate_passes):
    from dataclasses import replace

    from stagemesh.contracts import bound_contract_from_record
    from stagemesh.domain import EvidenceKind
    from stagemesh.survivor_wave import subprocess_task_runner
    from stagemesh.validation import current_validation_outcome

    project = _project(tmp_path, ["1"])
    provider_marker = tmp_path / "provider-launched"
    provider = tmp_path / "provider.py"
    provider.write_text(
        "from pathlib import Path\n"
        f"Path({str(provider_marker)!r}).touch()\n",
        encoding="utf-8",
    )
    (project / ".stagemesh/config.json").write_text(json.dumps({
        "providers": {
            "builder": {"command": f'"{sys.executable}" "{provider}" builder', "capabilities": ["IMPLEMENT"]},
            "reviewer": {"command": f'"{sys.executable}" "{provider}" reviewer', "capabilities": ["REVIEW"]},
        },
        "authorization": {"unattended_providers": ["builder", "reviewer"]},
        "routing": {"require_independent_review": True},
        "diagnosis": {"provider": "builder", "dispatch": "every_failure"},
    }), encoding="utf-8")
    gate_log = tmp_path / "gate.log"
    oracle = [
        sys.executable, "-c", f"from pathlib import Path; "
        f"Path({str(gate_log)!r}).open('a').write('gate\\n'); "
        f"raise SystemExit({0 if gate_passes else 1})",
    ]
    contract = {**FAKE_CONTRACT, "required_tests": [{"name": "oracle", "command": oracle}]}
    (project / ".stagemesh/contracts/1.json").write_text(json.dumps(contract), encoding="utf-8")
    _, seeded = _run(project, "--task", "1", "--max-steps", "2")
    assert seeded["stop_reason"] == "MAX_STEPS"
    db_path = project / ".stagemesh/stagemesh.sqlite3"
    with contextlib.closing(Store(db_path)) as store:
        task = store.get_task("1")
        assert task["stage"] == Stage.VALIDATE
        candidate = store.latest_candidate("1")["sha"]
        bind_task_contract(store, project, "1", store.task_baseline("1"))
        for provider_name, role in (("builder", "IMPLEMENT"), ("reviewer", "REVIEW")):
            store.add_audit_event("provider.failure", {
                "provider": provider_name, "stage": role, "reason": "quota_rate_limit", "retry_at": time.time() + 3600,
            })
    monkeypatch.setenv("PYTHONPATH", str(Path(cli_module.__file__).resolve().parents[1]))
    restricted_child = subprocess_task_runner(project, unattended=True, retained_stage_only=True)
    first = restricted_child("1", 12)
    assert first.stop_reason == "WAITING_FOR_CAPACITY", first
    with contextlib.closing(Store(db_path)) as reopened:
        task = reopened.get_task("1")
        assert task["stage"] == (Stage.REVIEW if gate_passes else Stage.VALIDATE)
        assert task["status"] == TaskStatus.OPEN
        assert reopened.latest_candidate("1")["sha"] == candidate
        bound = reopened.contract_binding("1", candidate)
        assert reopened.has_bound_evidence(
            "1", candidate, EvidenceKind.VALIDATION, bound["digest"],
            EvidenceStatus.PASSED if gate_passes else EvidenceStatus.FAILED,
        )
        assert not reopened.task_remediation_count("1", Stage.VALIDATE)
        assert not list(reopened.task_audit_events("task.recovery_round", "1"))
        assert not list(reopened.running_executions())
        if not gate_passes:
            binding = bound_contract_from_record(dict(bound))
            assert current_validation_outcome(reopened, project, "1", candidate, binding) == (EvidenceStatus.FAILED, True)
            for stale_binding in (replace(binding, baseline_sha="b" * 40), replace(binding, version=binding.version + 1)):
                assert not current_validation_outcome(reopened, project, "1", candidate, stale_binding)[1]
    second = restricted_child("1", 12)
    assert second.stop_reason == "REFUSED:retained_stage_unavailable", second
    assert gate_log.read_text(encoding="utf-8") == "gate\n"
    assert not provider_marker.exists()

    if not gate_passes:
        _, ordinary = _run(project, "--task", "1", "--max-steps", "1")
        assert ordinary["stop_reason"] == "MAX_STEPS"
        with contextlib.closing(Store(db_path)) as reopened:
            assert reopened.task_remediation_count("1", Stage.VALIDATE) == 1
            assert reopened.get_task("1")["stage"] == Stage.IMPLEMENT
        assert gate_log.read_text(encoding="utf-8") == "gate\n"
    assert not provider_marker.exists()


def test_window_child_reports_provider_cooldown_as_capacity(tmp_path, monkeypatch):
    from stagemesh.survivor_wave import subprocess_task_runner

    project = _project(tmp_path, ["1"], config={
        "providers": {"builder": {"command": f'"{sys.executable}" -c pass', "capabilities": ["IMPLEMENT"]}},
        "authorization": {"unattended_providers": ["builder"]},
        "routing": {"require_independent_review": False},
    })
    _, seeded = _run(project, "--task", "1", "--max-steps", "1")
    assert seeded["final"]["stage"] == Stage.IMPLEMENT
    db_path = project / ".stagemesh/stagemesh.sqlite3"
    with contextlib.closing(Store(db_path)) as store:
        store.add_audit_event("provider.failure", {
            "task_id": "1", "provider": "builder", "stage": "IMPLEMENT",
            "reason": "provider_qualification_command_changed", "retry_at": time.time() + 900,
        })
    monkeypatch.setenv("PYTHONPATH", str(Path(cli_module.__file__).resolve().parents[1]))
    result = subprocess_task_runner(project, unattended=True)("1", 1)

    assert result.stop_reason == "WAITING_FOR_CAPACITY", result
    assert "provider_qualification_command_changed" in result.message
    with contextlib.closing(Store(db_path)) as store:
        assert store.get_task("1")["status"] == TaskStatus.OPEN
        assert store.latest_candidate("1") is None


def test_retained_child_integrates_exact_already_verified_candidate(tmp_path, monkeypatch):
    from stagemesh.domain import EvidenceKind
    from stagemesh.survivor_wave import subprocess_task_runner

    project = _project(tmp_path, ["1"], config={"routing": {"require_independent_review": False}})
    _, seeded = _run(project, "--task", "1", "--max-steps", "4")
    assert seeded["final"]["stage"] == Stage.INTEGRATE
    db_path = project / ".stagemesh/stagemesh.sqlite3"
    with contextlib.closing(Store(db_path)) as store:
        candidate = store.latest_candidate("1")["sha"]
        bound = store.contract_binding("1", candidate)
        assert store.has_bound_evidence("1", candidate, EvidenceKind.VALIDATION, bound["digest"])
        assert store.has_bound_evidence("1", candidate, EvidenceKind.REVIEW, bound["digest"])
    monkeypatch.setenv("PYTHONPATH", str(Path(cli_module.__file__).resolve().parents[1]))
    result = subprocess_task_runner(project, unattended=True, retained_stage_only=True)("1", 12)
    assert result.stop_reason == "DONE", result
    with contextlib.closing(Store(db_path)) as reopened:
        assert reopened.has_bound_evidence("1", candidate, EvidenceKind.INTEGRATION, bound["digest"])
        assert reopened.get_task("1")["status"] == TaskStatus.DONE
    assert GitWorkspace(project).head() == candidate


@pytest.mark.parametrize("stage", [Stage.VALIDATE, Stage.INTEGRATE])
def test_retained_child_never_rebases_candidate_after_target_advance(tmp_path, monkeypatch, stage):
    from stagemesh.domain import EvidenceKind
    from stagemesh.survivor_wave import subprocess_task_runner

    project = _project(tmp_path, ["1"], config={"routing": {"require_independent_review": False}})
    steps = "2" if stage is Stage.VALIDATE else "4"
    _, seeded = _run(project, "--task", "1", "--max-steps", steps)
    assert seeded["final"]["stage"] == stage
    db_path = project / ".stagemesh/stagemesh.sqlite3"
    with contextlib.closing(Store(db_path)) as store:
        bind_task_contract(store, project, "1", store.task_baseline("1"))
        candidate = store.latest_candidate("1")["sha"]
    workspace = GitWorkspace(project)
    (project / "unrelated.txt").write_text("another task landed\n", encoding="utf-8")
    workspace.run("add", "unrelated.txt")
    workspace.run("commit", "-m", "Advance integration target")
    integration_tip = workspace.head()
    monkeypatch.setenv("PYTHONPATH", str(Path(cli_module.__file__).resolve().parents[1]))

    result = subprocess_task_runner(project, unattended=True, retained_stage_only=True)("1", 12)

    assert result.stop_reason == "WAITING_FOR_CAPACITY", result
    assert workspace.head() == integration_tip
    with contextlib.closing(Store(db_path)) as reopened:
        assert reopened.latest_candidate("1")["sha"] == candidate
        bound = reopened.contract_binding("1", candidate)
        assert not list(reopened.task_audit_events("integration.rebased", "1"))
        if stage is Stage.VALIDATE:
            assert reopened.get_task("1")["stage"] == Stage.REVIEW
            assert reopened.has_bound_evidence("1", candidate, EvidenceKind.VALIDATION, bound["digest"])
        else:
            assert reopened.get_task("1")["stage"] == Stage.INTEGRATE
            assert reopened.has_bound_evidence(
                "1", candidate, EvidenceKind.INTEGRATION, bound["digest"], EvidenceStatus.FAILED,
            )


def test_retained_child_requires_configured_planner_receipt(tmp_path, monkeypatch):
    from test_spec_planning import _payload

    from stagemesh.spec_planning import freeze_planning_spec, planning_artifact_paths
    from stagemesh.survivor_wave import subprocess_task_runner

    project = _project(tmp_path, ["1"])
    _run(project, "--task", "1", "--max-steps", "2")
    with contextlib.closing(Store(project / ".stagemesh/stagemesh.sqlite3")) as store:
        baseline = store.task_baseline("1")
        contract_hash = bind_task_contract(store, project, "1", baseline).digest
    spec = {**_payload(), "contract_hash": contract_hash, "baseline_sha": baseline}
    spec_path, approval_path = planning_artifact_paths(project, "1")
    spec_path.parent.mkdir(exist_ok=True)
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    approval_path.write_text(json.dumps({
        "approved": True, "planning_spec_hash": freeze_planning_spec(spec).digest,
    }), encoding="utf-8")
    (project / ".stagemesh/config.json").write_text(json.dumps({
        "providers": {"planner": {"command": f'"{sys.executable}" -c "pass"', "capabilities": ["REVIEW"]}},
        "authorization": {"unattended_providers": ["planner"]},
        "planning_gate": {"require_approved_spec": True, "planner_provider": "planner"},
    }), encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(Path(cli_module.__file__).resolve().parents[1]))
    result = subprocess_task_runner(project, unattended=True, retained_stage_only=True)("1", 12)
    assert result.stop_reason == "REFUSED:planning_execution", result
    assert "requires a matching successful execution receipt" in result.message


@pytest.mark.parametrize("changes_stage", [True, False])
def test_retained_child_refuses_stage_or_candidate_drift_before_dispatch(tmp_path, changes_stage):
    project = _project(tmp_path, ["1"])
    _run(project, "--task", "1", "--max-steps", "2")
    with contextlib.closing(Store(project / ".stagemesh/stagemesh.sqlite3")) as store:
        bind_task_contract(store, project, "1", store.task_baseline("1"))
        assert store.get_task("1")["stage"] == Stage.VALIDATE

        def make_coordinator(target):
            if changes_stage:
                store.advance_task("1", Stage.REVIEW)
            else:
                store.add_candidate("1", "b" * 40, "synthetic", True)
            return cli_module.Coordinator(store, project, target=target)

        result = run_ready(store, project, make_coordinator, task_id="1", retained_stage_only=True)
        assert result.stop_reason == "REFUSED:stage_dispatch_ineligible"
        assert result.steps == []
        assert not list(store.running_executions())


def _register_workload_task(store: Store, task_id: str, source_id: str) -> None:
    now = time.time()
    with store.conn:
        store.conn.execute(
            "INSERT INTO tasks(id, title, stage, status, source, source_id, project, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'github', ?, NULL, ?, ?)",
            (task_id, f"task {task_id}", Stage.PLAN, TaskStatus.OPEN, source_id, now, now),
        )


@pytest.mark.parametrize("explicit", [False, True])
def test_configured_workload_mutation_after_serial_selection_blocks_before_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool
) -> None:
    fixture = _full_fixture(tmp_path)
    _register_workload_task(fixture.store, "task-0", "1000")
    import stagemesh.run_ready as run_ready_module

    original_choose = run_ready_module.choose_task

    def choose_then_mutate(*args: object, **kwargs: object):
        selection = original_choose(*args, **kwargs)
        changed = json.loads(fixture.path.read_text(encoding="utf-8"))
        changed["changes"][0]["scenarios"] += 1
        changed["changes"][1]["scenarios"] -= 1
        fixture.write(changed)
        return selection

    monkeypatch.setattr(run_ready_module, "choose_task", choose_then_mutate)
    coordinator_created = False

    def make_coordinator(_target: TargetSelection):
        nonlocal coordinator_created
        coordinator_created = True
        raise AssertionError("coordinator must not be created after workload identity changes")

    try:
        summary = run_ready_module.run_ready(
            fixture.store,
            fixture.project,
            make_coordinator,
            task_id="task-0" if explicit else None,
            max_steps=1,
        )
        assert summary.started is False
        assert summary.stop_reason == "REFUSED:selection_changed"
        assert coordinator_created is False
        assert fixture.store.conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
        assert fixture.store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
        assert fixture.store.task_contract("task-0") is None
    finally:
        fixture.store.close()


def test_completes_a_fake_task_through_done(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    code, result = _run(project)
    assert code == 0, result
    assert result["stop_reason"] == "DONE" and result["succeeded"] is True
    assert result["task_id"] == "T-1" and result["final"]["stage"] == "DONE"
    steps = result["steps"]
    assert [s["step"] for s in steps] == list(range(1, len(steps) + 1))
    assert steps[0]["previous"]["stage"] == "PLAN"
    assert result["message"] == ""
    assert steps[-1]["new"]["latest_validation"] == "PASSED" and steps[-1]["new"]["latest_review"] == "PASSED"
    assert steps[-1]["new"]["latest_candidate"]
    assert any(step["new"]["latest_agent"] == "fake" for step in steps)


def test_formatted_step_reports_selected_coding_agent(tmp_path: Path) -> None:
    from stagemesh.run_ready import format_step

    project = _project(tmp_path, ["T-1"])
    code, result = _run(project)
    assert code == 0, result
    lines = [format_step(step) for step in result["steps"]]
    assert any("actor: fake" in line for line in lines)


def test_continue_human_output_is_operator_timeline(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "continue", "--dry-run", "--task", "T-1"])

    text = out.getvalue()
    assert code == 0
    assert text.count("StageMesh run") == 1
    assert "task: T-1  task T-1" in text
    assert "workspace:" in text
    assert "protected: main checkout is not edited" in text
    assert "[2] IMPLEMENT" in text and "status: running" in text
    assert "actor: fake" in text
    assert "candidate:" in text
    assert text.count("actor: fake") == 1
    assert "actor: builtin-validator" in text
    assert "actor: builtin-deterministic-fallback" in text
    assert "actor: builtin-integrator" in text
    assert "stopped: done" in text


def test_continue_human_output_shows_live_provider_selection(tmp_path: Path) -> None:
    provider = tmp_path / "provider.py"
    provider.write_text(
        "\n".join(
            [
                "from pathlib import Path",
                "import sys",
                "prompt = sys.stdin.read()",
                "if 'Review candidate' in prompt:",
                "    print('{\"decision\":\"PASS\"}')",
                "else:",
                "    Path('stagemesh-task-T-1.txt').write_text('implemented\\n', encoding='utf-8')",
            ]
        ),
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{provider}"'
    project = _project(
        tmp_path,
        ["T-1"],
        config={
            "providers": {
                "missing": "stagemesh-no-such-cli-xyz",
                "writer": command,
                "reviewer": command,
            },
            "routing": {
                "mode": "STAGED",
                "require_independent_review": False,
                "pools": {"IMPLEMENT": ["missing", "writer"], "REVIEW": ["reviewer"]},
            },
        },
    )
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "continue", "--task", "T-1"])

    text = out.getvalue()
    assert code == 0, text
    assert "skipped missing: cli_not_installed" in text
    assert "selected implementation provider writer" in text
    assert text.index("selected implementation provider writer") < text.index("actor: writer")
    assert text.count("selected implementation provider writer") == 1
    assert "missing: skipped, not authenticated or unavailable" not in text


def test_parallel_continue_logs_provider_selection_as_coordinator_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, ["T-1"])

    def fake_build(args, project, config, store, target, provider_log=None, *, parallel=None):
        assert parallel is not None
        provider_log("  selected implementation provider codex (built-in default provider): least_recently_used")
        return object(), {"provider": "codex", "review_provider": "dynamic-pool:claude"}

    def fake_run(self):
        task_store = Store(self.store.db_path)
        try:
            self.make_coordinator(TargetSelection("T-1"), task_store, "T-1")
        finally:
            task_store.close()
        summary = cli_module.ParallelSummary(self.concurrency)
        summary.stop_reason = "DONE"
        return summary

    monkeypatch.setattr(cli_module, "_build_coordinator", fake_build)
    monkeypatch.setattr(cli_module.ParallelRunner, "run", fake_run)
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "continue", "--parallel", "2", "--dry-run"])

    text = out.getvalue()
    assert code == 0, text
    assert "[T-1] selected implementation provider codex" in text
    assert text.index("[T-1] selected implementation provider codex") < text.index("Parallel run stopped")


def test_auto_continue_walks_to_next_task_after_provider_pool_exhaustion(tmp_path: Path, monkeypatch) -> None:
    project = _project(tmp_path, ["A-1", "B-1"])
    calls = []

    def fake_run_ready(*args, **kwargs):
        calls.append(kwargs.get("task_id"))
        if len(calls) == 1:
            return cli_module.RunSummary(
                True,
                "NO_PROGRESS",
                task_id="A-1",
                detail={
                    "failure": {
                        "event": "task.implementation_unsuccessful",
                        "reason": "all_implementation_providers_no_progress: claude: no_implementation_change",
                        "pool_exhausted": True,
                        "provider_sequence": ["claude"],
                    }
                },
            )
        return cli_module.RunSummary(True, "DONE", task_id="B-1", final={"stage": "DONE"})

    monkeypatch.setattr(cli_module, "run_ready", fake_run_ready)
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "continue", "--dry-run", "--json"])

    data = json.loads(out.getvalue())
    assert code == 0
    assert len(calls) == 2
    assert data["task_id"] == "B-1" and data["stop_reason"] == "DONE"
    assert data["detail"]["continued_after_provider_exhaustion"][0]["task_id"] == "A-1"

def test_json_continue_keeps_human_timeline_off_stdout(tmp_path: Path) -> None:
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(_project(tmp_path, ["T-1"])), "continue", "--dry-run", "--json"])

    data = json.loads(out.getvalue())
    assert code == 0 and data["stop_reason"] == "DONE"
    assert "StageMesh run" not in out.getvalue()
    assert "stopped:" not in out.getvalue()


def test_timeline_notices_only_show_fallback_skip_or_refusal() -> None:
    from stagemesh.run_ready import format_step

    step = {
        "step": 2,
        "task_id": "T-1",
        "progressed": 1,
        "previous": {"stage": "IMPLEMENT", "status": "OPEN"},
        "new": {
            "stage": "VALIDATE",
            "status": "OPEN",
            "latest_candidate": "abc123def456",
            "latest_candidate_provider": "claude",
            "latest_agent": "claude",
            "latest_evidence": {},
        },
    }
    text = format_step(
        step,
        notices=[
            "stage IMPLEMENT starting for task T-1",
            "  selected implementation provider codex",
            "  fallback: codex failed (provider_timeout) -> trying claude",
            "  final implementation provider: claude; candidate abc123def456; result SUCCEEDED",
            "  skipped grok: cli_not_installed: 'grok' is not callable on PATH",
        ],
    )

    assert "[2] IMPLEMENT  claude" in text
    assert "selected implementation provider" not in text
    assert "final implementation provider" not in text
    assert "fallback: codex failed (provider_timeout) -> trying claude" in text
    assert "grok: skipped, not authenticated or unavailable" in text


def test_timeline_shows_independent_review_refusal_only_as_notice() -> None:
    from stagemesh.run_ready import format_step

    step = {
        "step": 4,
        "task_id": "T-1",
        "progressed": 0,
        "previous": {"stage": "REVIEW", "status": "OPEN"},
        "new": {
            "stage": "REVIEW",
            "status": "OPEN",
            "latest_candidate": "abc123def456",
            "latest_candidate_provider": "codex",
            "latest_agent": "codex",
            "latest_evidence": {
                "review": {
                    "status": "CAPACITY",
                    "payload": {
                        "review_provider": "dynamic-pool:",
                        "independent_review_required": True,
                    },
                },
            },
        },
    }

    text = format_step(
        step,
        notices=[
            "  provider pool considered: codex",
            "  REFUSED: independent review cannot be satisfied; providers considered: codex: not_independent",
        ],
    )

    assert "result: capacity" in text
    assert "[4] REVIEW  dynamic-pool:" in text
    assert "provider pool considered" not in text
    assert "reason: independent review cannot be satisfied" in text


def test_timeline_uses_stage_actor_not_stale_implementation_provider() -> None:
    from stagemesh.run_ready import format_step

    base = {
        "task_id": "T-1",
        "progressed": 1,
        "previous": {"status": "OPEN"},
        "new": {
            "status": "OPEN",
            "latest_candidate": "abc123def456",
            "latest_candidate_provider": "codex",
            "latest_agent": "codex",
            "latest_evidence": {
                "validation": {"status": "FAILED", "payload": {"validator": "contract", "validation_checks": {}}},
                "review": {
                    "status": "FAILED",
                    "payload": {
                        "review_provider": "claude",
                        "review_execution_provider": "claude",
                        "independent_review_required": True,
                        "independent_reviewer": True,
                    },
                },
                "integration": {
                    "status": "FAILED",
                    "payload": {"integrator": "builtin", "integration_ref": "refs/heads/integration"},
                },
            },
        },
    }

    validation = format_step({**base, "step": 3, "previous": {**base["previous"], "stage": "VALIDATE"}, "new": {**base["new"], "stage": "IMPLEMENT"}})
    review = format_step({**base, "step": 4, "previous": {**base["previous"], "stage": "REVIEW"}, "new": {**base["new"], "stage": "IMPLEMENT"}})
    integration = format_step({**base, "step": 5, "previous": {**base["previous"], "stage": "INTEGRATE"}, "new": {**base["new"], "stage": "IMPLEMENT"}})

    assert "[3] VALIDATE  contract" in validation and "VALIDATE  codex" not in validation
    assert "[4] REVIEW  claude" in review and "REVIEW  codex" not in review
    assert "[5] INTEGRATE  builtin" in integration and "INTEGRATE  codex" not in integration


def test_running_implementation_header_does_not_show_stale_candidate_provider() -> None:
    from stagemesh.run_ready import format_running

    text = format_running(
        3,
        "T-1",
        {
            "stage": "IMPLEMENT",
            "latest_candidate_provider": "codex",
            "latest_agent": "codex",
            "active_claim": None,
        },
    )

    assert text.splitlines()[0] == "[3] IMPLEMENT"
    assert "codex" not in text


def test_running_implementation_header_uses_active_claim_actor() -> None:
    from stagemesh.run_ready import format_running

    text = format_running(
        3,
        "T-1",
        {
            "stage": "IMPLEMENT",
            "latest_candidate_provider": "codex",
            "latest_agent": "codex",
            "active_claim": {"stage": "IMPLEMENT", "agent": "claude"},
        },
    )

    assert text.splitlines()[0] == "[3] IMPLEMENT  claude"


def test_workspace_mutation_block_reports_integrity_failure_not_retry_budget(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    cli_module._sync_all_sources(store, project, cli_module.load_config(project), "T-1")

    class MutationExecutor(Executor):
        name = "claude"

        def run(self, store: Store, task_id: str, claim_id: str | None, project: Path) -> ExecutionResult:
            return ExecutionResult(ExecutionStatus.FAILED, failure_reason=EXTERNAL_WORKSPACE_MUTATION)

    summary = run_ready(
        store,
        project,
        lambda target: cli_module.Coordinator(store, project, executor=MutationExecutor(), target=target),
        task_id="T-1",
        max_steps=3,
    )

    assert summary.stop_reason == "BLOCKED"
    assert "workspace integrity failed at IMPLEMENT" in summary.message
    assert "retry-task after review" not in summary.message

def test_no_progress_stop_reason_is_human_readable() -> None:
    from stagemesh.run_ready import RunSummary, format_stop

    summary = RunSummary(
        started=True,
        stop_reason="NO_PROGRESS",
        task_id="T-1",
        message="task.implementation_unsuccessful: provider_timeout",
        final={"stage": "IMPLEMENT", "status": "OPEN"},
    )

    text = format_stop(summary)
    assert "stopped: no progress" in text
    assert "reason: task.implementation_unsuccessful: provider_timeout" in text


def test_refuses_when_no_eligible_task(tmp_path: Path) -> None:
    code, result = _run(_project(tmp_path, []))
    assert code == 2 and result["stop_reason"] == "REFUSED:no_eligible_task" and result["started"] is False


def test_refuses_multiple_eligible_tasks_without_task_flag(tmp_path: Path) -> None:
    project = _project(tmp_path, ["A-1", "B-1"], config={"task_selection": {"auto_select": False}})
    code, result = _run(project)
    assert code == 2 and result["stop_reason"] == "REFUSED:multiple_eligible_tasks"
    assert sorted(result["detail"]["eligible"]) == ["A-1", "B-1"]
    code, result = _run(project, "--task", "A-1")
    assert code == 0 and result["task_id"] == "A-1"
    other = Store(project / ".stagemesh" / "stagemesh.sqlite3").get_task("B-1")
    assert other["stage"] == "PLAN"  # the unselected task was never advanced


def test_refuses_task_without_contract(tmp_path: Path) -> None:
    code, result = _run(_project(tmp_path, ["T-1"], contracts=[]), "--no-auto-plan")
    assert code == 2 and result["stop_reason"] == "REFUSED:missing_contract"


def test_recovers_provably_dead_stale_claim_then_completes(tmp_path: Path) -> None:
    project, store = _setup(tmp_path, FAKE_CONTRACT)
    proc = subprocess.Popen(SLEEPER)
    execution_id = _running_execution(store, proc)
    proc.kill()
    proc.wait()
    store.close()

    code, result = _run(project, "--task", TASK)

    assert code == 0, result
    assert [r["execution_id"] for r in result["recovered"]] == [execution_id]
    assert result["stop_reason"] == "DONE"
    reopened = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    assert reopened.conn.execute("SELECT status FROM executions WHERE id=?", (execution_id,)).fetchone()[0] == "FAILED"


def test_does_not_recover_live_or_unknown_executions(tmp_path: Path) -> None:
    for live in (True, False):
        base = tmp_path / ("live" if live else "unknown")
        base.mkdir()
        project, store = _setup(base, FAKE_CONTRACT)
        proc = subprocess.Popen(SLEEPER) if live else None
        try:
            execution_id = _running_execution(store, proc)
            store.close()
            code, result = _run(project, "--task", TASK)
            assert code == 2 and result["stop_reason"] == "REFUSED:active_execution", result
            assert result["recovered"] == []
            reopened = Store(project / ".stagemesh" / "stagemesh.sqlite3")
            assert reopened.conn.execute("SELECT status FROM executions WHERE id=?", (execution_id,)).fetchone()[0] == "RUNNING"
            assert reopened.get_task(TASK)["status"] == "CLAIMED"
            reopened.close()
        finally:
            if proc is not None:
                proc.kill()
                proc.wait()


def test_stops_at_max_steps_with_clear_reason(tmp_path: Path) -> None:
    code, result = _run(_project(tmp_path, ["T-1"]), "--max-steps", "2")
    assert code == 1
    assert result["stop_reason"] == "MAX_STEPS" and result["steps_run"] == 2
    assert result["final"]["stage"] != "DONE" and "2 steps" in result["message"]


def _block_other(project: Path, source_id: str = "X-1") -> str:
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    other = store.upsert_task("blocked one", source="local", source_id=source_id)
    store.block_task(other)
    store.close()
    return other


def _status(project: Path, task_id: str) -> str:
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        return str(store.get_task(task_id)["status"])
    finally:
        store.close()


def test_health_still_reports_blocked_tasks(tmp_path: Path) -> None:
    from stagemesh.observability import health

    project = _project(tmp_path, ["T-1"])
    _block_other(project)
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    report = health(store)
    store.close()
    assert report.blocked_task_count > 0 and "blocked_tasks" in report.current_problems and not report.ok


def test_unrelated_blocked_task_does_not_stop_explicit_run(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    blocked = _block_other(project)
    code, result = _run(project, "--task", "T-1")
    assert code == 0 and result["stop_reason"] == "DONE" and result["task_id"] == "T-1", result
    assert _status(project, blocked) == "BLOCKED"  # never auto-mutated


def test_unrelated_blocked_task_does_not_stop_auto_run(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    blocked = _block_other(project)
    code, result = _run(project)
    assert code == 0 and result["stop_reason"] == "DONE" and result["task_id"] == "T-1", result
    assert result["selection"]["task_id"] == "T-1" and result["selection"]["mode"] != "explicit"
    assert _status(project, blocked) == "BLOCKED"


def test_explicit_blocked_task_is_refused_without_execution(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    blocked = _block_other(project)
    code, result = _run(project, "--task", blocked)
    assert code == 2 and result["stop_reason"] == "REFUSED:task_blocked" and result["started"] is False, result
    assert "retry-task" in result["message"] and result["steps_run"] == 0
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
    store.close()
    assert _status(project, blocked) == "BLOCKED"


def test_current_failed_executions_remain_nonfatal_but_global_hazards_fatal(tmp_path: Path) -> None:
    from stagemesh.observability import health
    from stagemesh.run_ready import current_problems

    _project, store = _setup(tmp_path, FAKE_CONTRACT)
    store.conn.execute("UPDATE tasks SET status='BLOCKED' WHERE id=?", (TASK,))
    store.conn.commit()
    assert "blocked_tasks" in health(store).current_problems
    assert current_problems(store) == ()
    # unknown execution: fatal
    claim = store.acquire_claim(TASK, "w", lease_seconds=-1)
    from stagemesh.domain import ExecutionKind

    execution_id = store.start_execution(task_id=TASK, claim_id=claim, kind=ExecutionKind.IMPLEMENTATION, pid=None)
    store.conn.execute("UPDATE executions SET status='UNKNOWN' WHERE id=?", (execution_id,))
    store.conn.commit()
    assert "unknown_executions" in current_problems(store)
    # failed execution alone: nonfatal
    store.conn.execute("UPDATE executions SET status='FAILED' WHERE id=?", (execution_id,))
    store.conn.commit()
    assert "unknown_executions" not in current_problems(store)
    assert "current_failed_executions" not in current_problems(store)
    store.close()


def test_stale_running_execution_remains_fatal_for_current_problems(tmp_path: Path) -> None:
    from stagemesh.run_ready import current_problems

    _project, store = _setup(tmp_path, FAKE_CONTRACT)
    proc = subprocess.Popen(SLEEPER)
    _running_execution(store, proc)
    proc.kill()
    proc.wait()
    store.conn.execute("UPDATE tasks SET status='BLOCKED' WHERE id=?", (TASK,))
    store.conn.commit()
    assert current_problems(store) == ("stale_running_executions",)
    store.close()


def test_continue_holds_legacy_validation_until_inspected_release(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    config = cli_module.load_config(project)
    cli_module._sync_all_sources(store, project, config, None)
    execution_id = store.start_execution(task_id="T-1", claim_id=None, kind=ExecutionKind.VALIDATION, actor="stagemesh-validator")
    store.close()

    code, result = _continue(project, "--max-steps", "1")

    assert code == 2, result
    assert result["stop_reason"] == "REFUSED:active_execution"
    assert not result["recovered"] and not result["started"]
    reopened = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    assert reopened.conn.execute("SELECT status FROM executions WHERE id=?", (execution_id,)).fetchone()[0] == "RUNNING"
    assert reopened.conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0
    reopened.close()
    from test_operator_workflow import _cli

    reason = "inspected controlled legacy fixture: no gate process exists"
    code, raw = _cli(project, "recover-stale", "--task", "T-1", "--release-unknown",
                     "--execution", execution_id, "--reason", reason, "--json")
    assert code == 0 and json.loads(raw)["actions"][0]["action"] == "RELEASED_BY_OPERATOR"
    reopened = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    releases = [json.loads(row["payload"]) for row in reopened.audit_events()
                if row["event_type"] == "recovery.operator_release_unknown"]
    assert len(releases) == 1 and releases[0]["execution_id"] == execution_id and releases[0]["reason"] == reason
    reopened.close()

    code, final = _continue(project, "--task", "T-1")

    assert code == 0, final
    assert final["stop_reason"] == "DONE"


def test_continue_recovers_orphaned_builtin_review_execution(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    config = cli_module.load_config(project)
    cli_module._sync_all_sources(store, project, config, None)
    execution_id = store.start_execution(
        task_id="T-1",
        claim_id=None,
        kind=ExecutionKind.REVIEW,
        actor="builtin-deterministic-fallback",
    )
    store.close()

    code, result = _continue(project, "--max-steps", "1")

    assert code == 1, result
    assert result["stop_reason"] == "MAX_STEPS"
    assert any(item["execution_id"] == execution_id and item["reason"] == "ORPHANED_BUILTIN_STAGE_EXECUTION" for item in result["recovered"])

    code, final = _continue(project, "--task", "T-1")

    assert code == 0, final
    assert final["stop_reason"] == "DONE"


def test_continue_recovers_orphaned_builtin_integration_execution(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    config = cli_module.load_config(project)
    cli_module._sync_all_sources(store, project, config, None)
    execution_id = store.start_execution(
        task_id="T-1",
        claim_id=None,
        kind=ExecutionKind.INTEGRATION,
        actor="stagemesh-integrator",
    )
    store.close()

    code, result = _continue(project, "--max-steps", "1")

    assert code == 1, result
    assert result["stop_reason"] == "MAX_STEPS"
    assert any(item["execution_id"] == execution_id and item["reason"] == "ORPHANED_BUILTIN_STAGE_EXECUTION" for item in result["recovered"])

    code, final = _continue(project, "--task", "T-1")

    assert code == 0, final
    assert final["stop_reason"] == "DONE"


def test_run_ready_recovers_dead_execution_created_during_tick_before_health_stop(tmp_path: Path) -> None:
    project = _project(tmp_path, ["A-1", "B-1"])
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    store.upsert_task("task A", source="local-backlog", source_id="A-1")
    store.upsert_task("task B", source="local-backlog", source_id="B-1")

    class CreatesDeadExecution:
        diagnosis_policy = DiagnosisPolicy()

        def __init__(self, target: TargetSelection) -> None:
            self.target = target

        def validate_target(self) -> None:
            assert self.target.task_id == "A-1"

        def tick(self) -> int:
            proc = subprocess.Popen(SLEEPER)
            identity = popen_identity(proc)
            execution_id = store.start_execution(
                task_id="B-1",
                claim_id=None,
                kind=ExecutionKind.IMPLEMENTATION,
                pid=identity.pid,
                process_create_time=identity.create_time,
                boot_id=identity.boot_id,
                executable=identity.executable,
            )
            proc.kill()
            proc.wait()
            store.advance_task("A-1", Stage.IMPLEMENT)
            assert store.conn.execute("SELECT status FROM executions WHERE id=?", (execution_id,)).fetchone()[0] == "RUNNING"
            return 1

    summary = run_ready(store, project, lambda target: CreatesDeadExecution(target), task_id="A-1", max_steps=1)

    assert summary.stop_reason == "MAX_STEPS", summary.to_dict()
    assert any(
        item["task_id"] == "B-1"
        and item["kind"] == ExecutionKind.IMPLEMENTATION
        and item["action"] == "RELEASED"
        and item["process_state"] == "DEAD"
        for item in summary.recovered
    )
    assert not any(item == "stale_running_executions" for item in summary.detail.get("problems", []))


def test_failed_review_runtime_path_reimplements_and_reaches_done(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    cli_module._sync_all_sources(store, project, cli_module.load_config(project), "T-1")

    class FailOnceReviewer:
        calls = 0

        def review(self, store: Store, task_id: str, candidate_sha: str, project: Path):
            self.calls += 1
            if self.calls == 1:
                return Reviewer(
                    findings=[
                        ReviewFinding(
                            identity=f"{candidate_sha}:first-review-failed",
                            severity="error",
                            message="first review failed",
                        )
                    ]
                ).review(store, task_id, candidate_sha, project)
            return Reviewer().review(store, task_id, candidate_sha, project)

    class UniqueExecutor(Executor):
        name = "fake"

        def __init__(self) -> None:
            self.runs = 0

        def run(self, store: Store, task_id: str, claim_id: str | None, project: Path) -> ExecutionResult:
            self.runs += 1
            try:
                with owned_workspace(store, project, task_id, ExecutionKind.IMPLEMENTATION, claim_id=claim_id) as lease:
                    execution_id = store.start_execution(
                        task_id=task_id,
                        claim_id=claim_id,
                        kind=ExecutionKind.IMPLEMENTATION,
                        actor=self.name,
                    )
                    lease.bind_execution(execution_id)
                    run_path = lease.path
                    record_task_baseline(store, task_id, run_path)
                    workspace = GitWorkspace(run_path)
                    workspace.init_if_needed()
                    lease.check("before_agent")
                    (run_path / f"stagemesh-task-{task_id}.txt").write_text(
                        f"implemented {task_id} attempt {self.runs}\n",
                        encoding="utf-8",
                    )
                    lease.after_agent()
                    sha = workspace.commit_all(
                        f"StageMesh implementation for {task_id} attempt {self.runs}",
                        attribution=attribution_for_worker("local-worker", self.name),
                    )
                    store.add_candidate(task_id, sha, self.name, durable_handoff=True)
                    lease.seal(sha)
                    store.finish_execution(execution_id, ExecutionStatus.SUCCEEDED, sha)
                    return ExecutionResult(ExecutionStatus.SUCCEEDED, sha, durable_handoff=True)
            except WorkspaceMutation:
                return ExecutionResult(ExecutionStatus.FAILED, failure_reason=EXTERNAL_WORKSPACE_MUTATION)

    reviewer = FailOnceReviewer()
    executor = UniqueExecutor()
    summary = run_ready(
        store,
        project,
        lambda target: cli_module.Coordinator(store, project, executor=executor, reviewer=reviewer, target=target),
        task_id="T-1",
        max_steps=12,
    )

    assert summary.stop_reason == "DONE", summary.to_dict()
    assert executor.runs == 2
    assert reviewer.calls == 2
    assert summary.final["latest_review"] == "PASSED"
    assert store.task_remediation_count("T-1", Stage.REVIEW) == 1


def test_unrelated_unknown_execution_still_refuses_run(tmp_path: Path) -> None:
    from stagemesh.domain import ExecutionKind

    project = _project(tmp_path, ["T-1"])
    other = _block_other(project)
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    claim = store.acquire_claim(other, "w", lease_seconds=-1)
    execution_id = store.start_execution(task_id=other, claim_id=claim, kind=ExecutionKind.IMPLEMENTATION, pid=None)
    store.conn.execute("UPDATE executions SET status='UNKNOWN' WHERE id=?", (execution_id,))
    store.conn.commit()
    store.close()
    code, result = _run(project, "--task", "T-1")
    assert code == 2 and result["stop_reason"] == "REFUSED:current_problems", result
    assert "unknown_executions" in result["detail"]["problems"] and "blocked_tasks" not in result["detail"]["problems"]


def _continue(project: Path, *argv: str) -> tuple[int, dict]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "continue", "--dry-run", "--json", *argv])
    return code, json.loads(out.getvalue())


def test_continue_defaults_to_supervised_run_to_completion(tmp_path: Path) -> None:
    code, result = _continue(_project(tmp_path, ["T-1"]))
    assert code == 0 and result["stop_reason"] == "DONE" and result["final"]["stage"] == "DONE"
    assert result["steps_run"] >= 5


@pytest.mark.parametrize(
    ("max_steps", "checkpoint_stage"),
    [
        (1, "IMPLEMENT"),
        (2, "VALIDATE"),
        (3, "REVIEW"),
        (4, "INTEGRATE"),
    ],
)
def test_continue_runtime_resume_matrix_reaches_done_from_each_stage(
    tmp_path: Path, max_steps: int, checkpoint_stage: str
) -> None:
    project = _project(tmp_path, ["T-1"])

    code, checkpoint = _continue(project, "--task", "T-1", "--max-steps", str(max_steps))

    assert code == 1, checkpoint
    assert checkpoint["stop_reason"] == "MAX_STEPS"
    assert checkpoint["final"]["stage"] == checkpoint_stage

    code, final = _continue(project, "--task", "T-1")

    assert code == 0, final
    assert final["stop_reason"] == "DONE"
    assert final["final"]["stage"] == "DONE"
    assert final["final"]["latest_validation"] == "PASSED"
    assert final["final"]["latest_review"] == "PASSED"


def test_continue_auto_rebinds_blocked_missing_validation_gate_when_contract_file_has_gate(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    cli_module._sync_all_sources(store, project, cli_module.load_config(project), "T-1")
    workspace = GitWorkspace(project)
    baseline = workspace.head()
    store.set_task_baseline("T-1", baseline)
    stale_contract = {"objective": "fake task", "allowed_files": ["stagemesh-task-*.txt", ".stagemesh/**"]}
    (project / ".stagemesh" / "contracts" / "T-1.json").write_text(json.dumps(stale_contract), encoding="utf-8")
    bind_task_contract(store, project, "T-1", baseline)
    (project / "stagemesh-task-T-1.txt").write_text("implemented before better contract existed\n", encoding="utf-8")
    workspace.run("add", "stagemesh-task-T-1.txt")
    workspace.run("commit", "-m", "candidate")
    candidate = workspace.head()
    store.add_candidate("T-1", candidate, "fake", True)
    store.advance_task("T-1", Stage.VALIDATE)

    assert Validator().validate(store, "T-1", candidate, project) is EvidenceStatus.FAILED
    store.add_task_remediation("T-1", Stage.VALIDATE, candidate)
    store.block_task("T-1")
    (project / ".stagemesh" / "contracts" / "T-1.json").write_text(json.dumps(FAKE_CONTRACT), encoding="utf-8")
    store.close()

    code, result = _continue(project, "--task", "T-1")

    assert code == 0, result
    assert result["stop_reason"] == "DONE"
    assert result["final"]["latest_validation"] == "PASSED"
    assert any(item.get("auto_recovery") == "missing_validation_gate" for item in result["recovered"])


def test_continue_auto_rechecks_blocked_validation_gate_once_after_environment_changes(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"], contracts=[])
    marker = tmp_path / "dependency-ready.marker"
    contract = {
        "objective": "fake task",
        "allowed_files": ["stagemesh-task-*.txt", ".stagemesh/**"],
        "required_tests": [
            {
                "name": "env-sensitive-gate",
                "command": [
                    sys.executable,
                    "-c",
                    (
                        "from pathlib import Path\n"
                        f"if not Path({str(marker)!r}).exists():\n"
                        "    raise ModuleNotFoundError(\"No module named 'psycopg'\")\n"
                    ),
                ],
            }
        ],
    }
    (project / ".stagemesh" / "contracts" / "T-1.json").write_text(json.dumps(contract), encoding="utf-8")
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    cli_module._sync_all_sources(store, project, cli_module.load_config(project), "T-1")
    workspace = GitWorkspace(project)
    baseline = workspace.head()
    store.set_task_baseline("T-1", baseline)
    bind_task_contract(store, project, "T-1", baseline)
    (project / "stagemesh-task-T-1.txt").write_text("implemented before environment was ready\n", encoding="utf-8")
    workspace.run("add", "stagemesh-task-T-1.txt")
    workspace.run("commit", "-m", "candidate")
    candidate = workspace.head()
    store.add_candidate("T-1", candidate, "fake", True)
    store.advance_task("T-1", Stage.VALIDATE)

    assert Validator().validate(store, "T-1", candidate, project) is EvidenceStatus.FAILED
    store.block_task("T-1")
    marker.write_text("ready\n", encoding="utf-8")
    store.close()

    code, result = _continue(project, "--task", "T-1")

    assert code == 0, result
    assert result["stop_reason"] == "DONE"
    assert result["final"]["latest_validation"] == "PASSED"
    assert any(item.get("auto_recovery") == "blocked_validation_recheck" for item in result["recovered"])


def test_continue_rechecks_legacy_environment_failure_misrouted_to_implementation(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"], contracts=[])
    marker = tmp_path / "node-dependencies-ready.marker"
    script = (
        "from pathlib import Path\n"
        "import sys\n"
        f"if not Path({str(marker)!r}).exists():\n"
        "    print(\"'vitest' is not recognized as an internal or external command\", file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
    )
    contract = {
        "objective": "fake task",
        "allowed_files": ["stagemesh-task-*.txt", ".stagemesh/**"],
        "required_tests": [{"name": "npm-test", "command": [sys.executable, "-c", script]}],
    }
    (project / ".stagemesh" / "contracts" / "T-1.json").write_text(json.dumps(contract), encoding="utf-8")
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    cli_module._sync_all_sources(store, project, cli_module.load_config(project), "T-1")
    workspace = GitWorkspace(project)
    baseline = workspace.head()
    store.set_task_baseline("T-1", baseline)
    bind_task_contract(store, project, "T-1", baseline)
    (project / "stagemesh-task-T-1.txt").write_text("candidate\n", encoding="utf-8")
    workspace.run("add", "stagemesh-task-T-1.txt")
    workspace.run("commit", "-m", "candidate")
    candidate = workspace.head()
    store.add_candidate("T-1", candidate, "fake", True)
    store.advance_task("T-1", Stage.VALIDATE)
    assert Validator().validate(store, "T-1", candidate, project) is EvidenceStatus.FAILED
    store.add_task_remediation("T-1", Stage.VALIDATE, candidate)
    store.advance_task("T-1", Stage.IMPLEMENT)
    marker.write_text("ready\n", encoding="utf-8")
    store.close()

    code, result = _continue(project, "--task", "T-1")

    assert code == 0, result
    assert result["stop_reason"] == "DONE"
    assert result["final"]["latest_validation"] == "PASSED"
    assert any(
        item.get("auto_recovery") == "misrouted_validation_environment_recheck"
        for item in result["recovered"]
    )
    reopened = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    assert reopened.task_remediation_count("T-1", Stage.VALIDATE) == 0
    assert reopened.open_findings_for_candidate("T-1", candidate) == []
    reopened.close()


def test_continue_task_supervises_only_that_task_to_done(tmp_path: Path) -> None:
    project = _project(tmp_path, ["A-1", "B-1"])
    code, result = _continue(project, "--task", "A-1")
    assert code == 0 and result["task_id"] == "A-1" and result["stop_reason"] == "DONE"
    assert Store(project / ".stagemesh" / "stagemesh.sqlite3").get_task("B-1") is None  # targeted sync skips it


def test_continue_default_refuses_ambiguous_selection(tmp_path: Path) -> None:
    code, result = _continue(_project(tmp_path, ["A-1", "B-1"], config={"task_selection": {"auto_select": False}}))
    assert code == 2 and result["stop_reason"] == "REFUSED:multiple_eligible_tasks"


def test_continue_once_keeps_single_tick_behavior(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    code, result = _continue(project, "--once", "--task", "T-1")
    assert code == 0
    assert "stop_reason" not in result and result["progressed"] == 1  # legacy summary shape: exactly one tick
    assert result["targeted_task_id"] == "T-1"
    assert Store(project / ".stagemesh" / "stagemesh.sqlite3").get_task("T-1")["stage"] == "IMPLEMENT"


def test_continue_once_returns_failure_when_adverse_gate_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path, ["T-1"])

    class BlockedCoordinator:
        last_adverse_block = None

        def tick(self) -> int:
            self.last_adverse_block = ("missing required adverse review",)
            return 1

    coordinator = BlockedCoordinator()
    monkeypatch.setattr(
        cli_module,
        "_build_coordinator",
        lambda *args, **kwargs: (
            coordinator,
            {
                "provider": "fake",
                "review_provider": "claude",
                "independent_review_configured": True,
                "require_independent_review": True,
                "integration_ref": "refs/heads/main",
            },
        ),
    )

    code, result = _continue(project, "--once", "--task", "T-1")

    assert code == 1
    assert result["stop_reason"] == "BLOCKED"
    assert result["progressed"] == 1
    assert result["message"] == "adverse review gate refused integration: missing required adverse review"


def test_refuses_contract_larger_than_the_store_limit(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    contract = dict(FAKE_CONTRACT, objective="x" * 11000)
    (project / ".stagemesh" / "contracts" / "T-1.json").write_text(json.dumps(contract), encoding="utf-8")
    code, result = _run(project)
    assert code == 2 and result["stop_reason"] == "REFUSED:invalid_contract"
    assert result["detail"]["limit"] == 10000 and result["detail"]["size"] > 10000
    assert result["detail"]["largest_sections"][0]["section"] == "objective"
    assert "Shorten the largest sections: objective (" in json.dumps(result)
    assert Store(project / ".stagemesh" / "stagemesh.sqlite3").latest_candidate("T-1") is None


def test_no_progress_reports_the_concrete_provider_failure(tmp_path: Path) -> None:
    from stagemesh.coordinator import Coordinator
    from stagemesh.execution import Executor
    from stagemesh.run_ready import run_ready

    class Exploding(Executor):
        name = "codex"

        def run(self, store, task_id, claim_id, project):
            raise RuntimeError("provider binary exploded")

    project = _project(tmp_path, ["T-1"])
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    store.upsert_task("t", source="local-backlog", source_id="T-1")

    summary = run_ready(store, project, lambda target: Coordinator(store, project, executor=Exploding(), target=target), task_id="T-1")

    assert summary.stop_reason == "NO_PROGRESS" and summary.final["stage"] == "IMPLEMENT"
    assert "RuntimeError: provider binary exploded" in summary.message
    assert summary.detail["failure"]["event"] == "task.implementation_unsuccessful"
    assert summary.detail["failure"]["executor"] == "codex"
