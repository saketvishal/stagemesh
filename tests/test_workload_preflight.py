from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path

import pytest

import stagemesh.cli as cli_module
from stagemesh import run_window
from stagemesh.cli import main
from stagemesh.contract_binding import ContractRejected, bind_task_contract
from stagemesh.git import GitWorkspace
from stagemesh.persistence import Store
from stagemesh.runtime_freshness import RuntimeFreshness
from stagemesh.scope_manifest import ScopeManifestError, parse_scope_manifest
from stagemesh.scoped_validation import candidate_operation_problem
from stagemesh.task_selection import contract_state
from stagemesh.workload_preflight import (
    freeze_workload_selection,
    preflight_workload,
    source_authority_digest,
    source_body_digest,
    workload_identity,
)

EXPECTED = {
    "active_changes": 77,
    "active_direct_children": 2,
    "children": 89,
    "delegated": 33,
    "direct": 42,
    "draft_children": 80,
    "historical_children": 4,
    "planning_only": 2,
    "registered_project_hold_children": 3,
    "scenarios": 339,
    "task_types": 7,
}
TASK_TYPES = (
    "typescript-node",
    "python-api",
    "ui-browser",
    "workflow",
    "multi-package",
    "data-migration",
    "recovery",
)


@dataclass
class WorkloadFixture:
    project: Path
    store: Store
    base: str
    snapshot: dict[str, object]

    @property
    def path(self) -> Path:
        return self.project / ".stagemesh" / "workload-preflight.json"

    def write(self, snapshot: dict[str, object] | None = None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(snapshot or self.snapshot, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


def _write(project: Path, name: str, text: str, *, executable: bool = False) -> None:
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if executable:
        path.chmod(0o755)


def _command(argv: list[str], targets: list[str]) -> dict[str, object]:
    return {"argv": argv, "cwd": ".", "timeout_seconds": 30, "targets": targets}


def _capability(task_type: str, files: list[dict[str, str]], base: str) -> dict[str, object]:
    paths = [item["path"] for item in files]
    if task_type == "typescript-node":
        target = paths[0]
        return {
            "aggregate_gate": "aggregate",
            "focused_test": target,
            "command": _command(["node", "--test", target], [target]),
        }
    if task_type == "python-api":
        target = paths[0]
        return {
            "aggregate_gate": "aggregate",
            "focused_test": target,
            "project_marker": "pyproject.toml",
            "command": _command(["tools/project-python", "-m", "pytest", target], [target]),
        }
    if task_type == "ui-browser":
        return {
            "aggregate_gate": "aggregate",
            "routes": ["/", "/settings"],
            "route_files": {"/": "web/index.html", "/settings": "web/settings.html"},
            "viewports": [[1280, 720], [390, 844]],
            "hash_manifest": paths[0],
            "loopback_only": True,
            "exact_candidate": True,
            "independent_decision": True,
        }
    if task_type == "workflow":
        return {
            "aggregate_gate": "aggregate",
            "workflow": paths[0],
            "job": "quality",
            "step": "Exact head",
            "head_ref": "${{ github.event.pull_request.head.sha }}",
            "authorized": True,
        }
    if task_type == "multi-package":
        packages = ["packages/a/package.json", "packages/b/package.json"]
        return {
            "aggregate_gate": "aggregate",
            "packages": packages,
            "dependency_order": packages,
            "commands": [_command(["python", package], [package]) for package in packages],
        }
    if task_type == "data-migration":
        profile = paths[0]
        return {
            "aggregate_gate": "aggregate",
            "profile": profile,
            "local_only": True,
            "disposable": True,
            "commands": {
                name: _command(["python", profile], [profile])
                for name in ("transaction", "migration", "rollback", "restart")
            },
        }
    checkpoints = {
        "planning": paths[0],
        "implementation": paths[1],
        "validation": paths[2],
    }
    return {
        "aggregate_gate": "aggregate",
        "checkpoints": checkpoints,
        "preserve_identities": {
            "spec": base,
            "base": base,
            "candidate": "UNBOUND",
            "process": "NONE",
        },
        "uncertain_process": "block",
        "command": _command(["python", paths[0]], [paths[0]]),
    }


def _direct_files(index: int) -> list[dict[str, str]]:
    if index == 3:
        return [{"path": ".github/workflows/quality.yml", "operation": "modify"}]
    if index == 5:
        return [{"path": "config/migration-test.json", "operation": "modify"}]
    if index == 6:
        return [
            {"path": f"generated/recovery-{name}.json", "operation": "create"}
            for name in ("planning", "implementation", "validation")
        ]
    names = (
        "ts.test.js",
        "test_api.py",
        "ui-hashes.json",
        "unused",
        "multi.txt",
        "migration-profile.json",
    )
    suffix = names[index] if index < len(names) else f"accepted-{index}.txt"
    return [{"path": f"generated/{suffix}", "operation": "create"}]


def _source_state(
    body: str, *, authority: str, hold_reason: str | None = None
) -> dict[str, object]:
    return {
        "objective": body,
        "state": "OPEN" if authority in {"READY", "PROJECT-HOLD"} else "CLOSED",
        "eligible": authority == "READY",
        "workload_authority": authority,
        "hold_reason": hold_reason,
        "revision": "fixture-source-v1",
    }


def _full_fixture(tmp_path: Path, *, setup_guard_only: bool = False) -> WorkloadFixture:
    project = tmp_path / "project"
    project.mkdir()
    git = GitWorkspace(project)
    git.init_if_needed()
    git.run("config", "user.email", "test@example.invalid")
    git.run("config", "user.name", "StageMesh Test")
    _write(project, "pyproject.toml", "[project]\nname='fixture'\n")
    _write(project, "tools/project-python", '#!/bin/sh\nexec python "$@"\n', executable=True)
    _write(project, "web/index.html", "<main>home</main>\n")
    _write(project, "web/settings.html", "<main>settings</main>\n")
    _write(
        project,
        "config/migration-test.json",
        json.dumps(
            {
                "endpoint": "postgresql://127.0.0.1/test_fixture",
                "disposable": True,
                "destructive_scope": "transaction",
            }
        )
        + "\n",
    )
    _write(project, "packages/a/package.json", '{"name":"a"}\n')
    _write(
        project,
        "packages/b/package.json",
        '{"name":"b","dependencies":{"a":"workspace:*"}}\n',
    )
    _write(
        project,
        ".github/workflows/quality.yml",
        "jobs:\n  quality:\n    steps:\n      - name: Exact head\n"
        "        run: echo '${{ github.event.pull_request.head.sha }}'\n",
    )

    child_ids = [] if setup_guard_only else [f"child-{index:02d}" for index in range(89)]
    parent_children: dict[str, list[str]] = {}
    offset = 0
    for parent_index in range(0 if setup_guard_only else 33):
        amount = 3 if parent_index < 23 else 2
        parent_children[f"change-{42 + parent_index:02d}"] = child_ids[offset : offset + amount]
        offset += amount

    manifest_files: dict[str, list[dict[str, str]]] = {}
    change_count = 2 if setup_guard_only else 77
    for index in range(change_count):
        change_id = f"change-{index:02d}"
        if index < 42:
            files = _direct_files(index)
            manifest = {"scope": "direct", "files": files, "children": []}
            manifest_files[change_id] = files
        elif index < 75:
            manifest = {
                "scope": "delegated",
                "files": [],
                "children": parent_children[change_id],
            }
            manifest_files[change_id] = []
        else:
            manifest = {"scope": "planning-only", "files": [], "children": []}
            manifest_files[change_id] = []
        _write(
            project,
            f"workloads/manifests/{change_id}.json",
            json.dumps(manifest, sort_keys=True) + "\n",
        )
    # Admission reads the executable bit from the frozen Git tree. Windows
    # chmod cannot set that bit, so declare it explicitly in the fixture index.
    git.run("add", "--", "tools/project-python")
    git.run("update-index", "--chmod=+x", "--", "tools/project-python")
    base = git.commit_all("fixture base")

    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    changes: list[dict[str, object]] = []
    source_states: dict[str, dict[str, object]] = {}
    for index in range(change_count):
        change_id = f"change-{index:02d}"
        implementation_id, specification_id = str(1000 + index), str(2000 + index)
        ready = index < 7
        kind = "direct" if index < 42 else "delegated" if index < 75 else "planning-only"
        authority = "READY" if ready else "ACCEPTED" if index < 42 else "PROJECT-HOLD"
        hold_reason = (
            "delegated or planning authority is not active" if authority == "PROJECT-HOLD" else None
        )
        implementation = _source_state(
            f"Governing specification issue: #{specification_id}\n"
            f"Approved specification commit: {base}",
            authority=authority,
            hold_reason=hold_reason,
        )
        specification = _source_state(
            f"Specification for implementation: #{implementation_id}\n"
            f"Approved exact revision: {base}",
            authority="ACCEPTED",
        )
        source_states[implementation_id] = implementation
        source_states[specification_id] = specification
        store.cache_source("github", implementation_id, implementation, "fresh")
        store.cache_source("github", specification_id, specification, "fresh")
        task_type = TASK_TYPES[index] if ready else None
        files = manifest_files[change_id]
        task_id = f"task-{index}" if kind == "direct" else None
        record: dict[str, object] = {
            "id": change_id,
            "kind": kind,
            "task_id": task_id,
            "implementation_source": {
                "id": implementation_id,
                "revision": str(implementation["revision"]),
                "body_digest": source_body_digest(str(implementation["objective"])),
                "digest": source_authority_digest(implementation),
            },
            "specification_source": {
                "id": specification_id,
                "revision": str(specification["revision"]),
                "body_digest": source_body_digest(str(specification["objective"])),
                "digest": source_authority_digest(specification),
            },
            "spec_pin": base,
            "manifest_revision": base,
            "manifest_path": f"workloads/manifests/{change_id}.json",
            "authority": authority,
            "hold_reason": hold_reason,
            "dependencies": [],
            "scenarios": 5 if index < 31 else 4,
            "task_type": task_type,
            "capability": _capability(str(task_type), files, base) if task_type else None,
        }
        changes.append(record)
        if ready:
            contract = {
                "objective": f"implement fixture {index}",
                "explicit": True,
                "allowed_files": sorted(item["path"] for item in files),
                "required_tests": [{"name": "aggregate", "command": ["python", "-c", "pass"]}],
            }
            _write(
                project,
                f".stagemesh/contracts/{task_id}.json",
                json.dumps(contract, sort_keys=True) + "\n",
            )

    children: list[dict[str, object]] = []
    parent_for = {child: parent for parent, values in parent_children.items() for child in values}
    for index, child_id in enumerate(child_ids):
        if index < 2:
            active = changes[index]
            children.append(
                {
                    "id": child_id,
                    "parent": parent_for[child_id],
                    "state": "ACTIVE-DIRECT",
                    "implementation_source": active["implementation_source"],
                    "active_change": active["id"],
                }
            )
        elif index < 5:
            source_id = str(3000 + index)
            state = _source_state(
                f"registered held child {child_id}",
                authority="PROJECT-HOLD",
                hold_reason="child specification is not active",
            )
            store.cache_source("github", source_id, state, "fresh")
            children.append(
                {
                    "id": child_id,
                    "parent": parent_for[child_id],
                    "state": "REGISTERED-PROJECT-HOLD",
                    "implementation_source": {
                        "id": source_id,
                        "revision": str(state["revision"]),
                        "body_digest": source_body_digest(str(state["objective"])),
                        "digest": source_authority_digest(state),
                    },
                    "active_change": None,
                }
            )
        else:
            children.append(
                {
                    "id": child_id,
                    "parent": parent_for[child_id],
                    "state": "HISTORICAL" if index < 9 else "DRAFT",
                    "implementation_source": None,
                    "active_change": None,
                }
            )
    snapshot: dict[str, object] = {
        "schema_version": 1,
        "base_revision": base,
        "expected": (
            dict.fromkeys(EXPECTED, 0) | {"active_changes": 2, "direct": 2, "scenarios": 10, "task_types": 2}
            if setup_guard_only else EXPECTED
        ),
        "changes": changes,
        "children": children,
    }
    fixture = WorkloadFixture(project, store, base, snapshot)
    fixture.write()
    return fixture


@pytest.fixture
def workload(tmp_path: Path) -> WorkloadFixture:
    fixture = _full_fixture(tmp_path)
    yield fixture
    fixture.store.close()


@pytest.fixture
def setup_guard_workload(tmp_path: Path) -> WorkloadFixture:
    # Two direct changes are sufficient to mutate a frozen selection while
    # keeping the snapshot valid and all aggregate scenario counts unchanged.
    fixture = _full_fixture(tmp_path, setup_guard_only=True)
    yield fixture
    fixture.store.close()


def test_complete_77_89_339_fixture_is_deterministic_and_provider_free(
    workload: WorkloadFixture,
) -> None:
    first = preflight_workload(workload.project, workload.store)
    second = preflight_workload(workload.project, workload.store)

    assert first["ok"] is True, json.dumps(first, sort_keys=True)
    assert first["counts"] == EXPECTED
    assert first["task_types"] == sorted(TASK_TYPES)
    assert first["snapshot_digest"] == second["snapshot_digest"]
    assert first["admissions"] == second["admissions"]
    assert first["provider_calls"] == first["network_calls"] == first["task_commands_run"] == 0


def test_child_classification_matches_materialization_boundary(workload: WorkloadFixture) -> None:
    report = preflight_workload(workload.project, workload.store)
    counts = report["counts"]
    assert counts["active_direct_children"] == 2
    assert counts["registered_project_hold_children"] == 3
    assert counts["historical_children"] == 4
    assert counts["draft_children"] == 80


@pytest.mark.parametrize(
    ("task_type", "mutate", "code"),
    [
        (
            "typescript-node",
            lambda item: item["command"].update(argv=["node", item["focused_test"]]),
            "typescript_command",
        ),
        (
            "python-api",
            lambda item: item["command"].update(argv=["python", item["focused_test"]]),
            "python_command",
        ),
        ("ui-browser", lambda item: item.update(loopback_only=False), "ui_evidence"),
        ("workflow", lambda item: item.update(authorized=False), "workflow_authority"),
        (
            "multi-package",
            lambda item: item.update(packages=[item["packages"][0]]),
            "multi_package",
        ),
        ("data-migration", lambda item: item.update(local_only=False), "migration_profile"),
        ("recovery", lambda item: item.update(uncertain_process="continue"), "recovery_identity"),
    ],
)
def test_each_task_type_has_a_stable_negative_case(
    workload: WorkloadFixture,
    task_type: str,
    mutate: object,
    code: str,
) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    change = next(item for item in snapshot["changes"] if item["task_type"] == task_type)
    mutate(change["capability"])
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == code


def test_global_count_cycle_and_stale_source_fail_closed(workload: WorkloadFixture) -> None:
    count_drift = copy.deepcopy(workload.snapshot)
    count_drift["expected"]["scenarios"] = 338
    workload.write(count_drift)
    assert (
        preflight_workload(workload.project, workload.store)["errors"][0]["code"]
        == "count_mismatch"
    )

    cycle = copy.deepcopy(workload.snapshot)
    cycle["changes"][0]["dependencies"] = ["change-01"]
    cycle["changes"][1]["dependencies"] = ["change-00"]
    workload.write(cycle)
    assert (
        preflight_workload(workload.project, workload.store)["errors"][0]["code"]
        == "dependency_cycle"
    )

    stale = copy.deepcopy(workload.snapshot)
    stale["changes"][0]["implementation_source"]["digest"] = "0" * 64
    workload.write(stale)
    assert (
        preflight_workload(workload.project, workload.store)["errors"][0]["code"] == "source_stale"
    )


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("missing", "source_incomplete"),
        ("incomplete", "source_incomplete"),
        ("changed-pin", "source_pin"),
        ("new-hold", "source_authority"),
        ("reciprocal", "source_binding"),
    ],
)
def test_source_cache_reconciliation_failures_are_global(
    workload: WorkloadFixture, case: str, code: str
) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    binding = snapshot["changes"][0]["implementation_source"]
    source_id = binding["id"]
    state = workload.store.source_state("github", source_id)
    if case == "missing":
        workload.store.conn.execute(
            "DELETE FROM source_cache WHERE source='github' AND source_id=?", (source_id,)
        )
        workload.store.conn.commit()
    else:
        if case == "incomplete":
            state["admission_pending"] = {"reason": "refresh incomplete"}
        elif case == "changed-pin":
            state["objective"] = (
                f"Governing specification issue: #2000\nApproved specification commit: {'f' * 40}"
            )
        elif case == "new-hold":
            state["eligible"] = False
        else:
            state["objective"] = (
                f"Governing specification issue: #2999\nApproved specification commit: {workload.base}"
            )
        workload.store.cache_source("github", source_id, state, "fresh")
        binding["body_digest"] = source_body_digest(str(state["objective"]))
        binding["digest"] = source_authority_digest(state)
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == code
    assert report["provider_calls"] == report["network_calls"] == report["task_commands_run"] == 0


def test_pin_duplicate_dependency_and_lost_gate_fail_closed(workload: WorkloadFixture) -> None:
    invalid_pin = copy.deepcopy(workload.snapshot)
    invalid_pin["changes"][0]["spec_pin"] = "f" * 40
    workload.write(invalid_pin)
    assert preflight_workload(workload.project, workload.store)["errors"][0]["code"] == "spec_pin"

    duplicate = copy.deepcopy(workload.snapshot)
    duplicate["changes"][1]["implementation_source"] = duplicate["changes"][0][
        "implementation_source"
    ]
    workload.write(duplicate)
    assert (
        preflight_workload(workload.project, workload.store)["errors"][0]["code"]
        == "duplicate_source"
    )

    unknown = copy.deepcopy(workload.snapshot)
    unknown["changes"][0]["dependencies"] = ["not-a-change"]
    workload.write(unknown)
    assert preflight_workload(workload.project, workload.store)["errors"][0]["code"] == "dependency"

    workload.write()
    contract_path = workload.project / ".stagemesh" / "contracts" / "task-0.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["required_tests"][0]["name"] = "renamed"
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    assert (
        preflight_workload(workload.project, workload.store)["errors"][0]["code"]
        == "aggregate_gate"
    )


def test_changed_manifest_fails_immutability(workload: WorkloadFixture) -> None:
    changed_manifest = copy.deepcopy(workload.snapshot)
    manifest_path = workload.project / "workloads" / "manifests" / "change-07.json"
    manifest_path.write_text(
        json.dumps(
            {
                "scope": "direct",
                "files": [{"path": "generated/changed.txt", "operation": "create"}],
                "children": [],
            }
        ),
        encoding="utf-8",
    )
    new_base = GitWorkspace(workload.project).commit_all("change manifest after authority")
    changed_manifest["base_revision"] = new_base
    workload.write(changed_manifest)
    assert preflight_workload(workload.project, workload.store)["errors"][0]["code"] == "manifest"


def test_unordered_shared_writers_are_rejected(workload: WorkloadFixture) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    shared = [{"path": "generated/shared.txt", "operation": "create"}]
    for index in (7, 8):
        path = workload.project / "workloads" / "manifests" / f"change-{index:02d}.json"
        path.write_text(
            json.dumps({"scope": "direct", "files": shared, "children": []}),
            encoding="utf-8",
        )
    new_base = GitWorkspace(workload.project).commit_all("shared writer manifests")
    snapshot["base_revision"] = new_base
    for change in snapshot["changes"]:
        change["spec_pin"] = new_base
        if change["task_type"] == "recovery":
            change["capability"]["preserve_identities"]["spec"] = new_base
            change["capability"]["preserve_identities"]["base"] = new_base
        if change["id"] in {"change-07", "change-08"}:
            change["manifest_revision"] = new_base
        implementation_id = change["implementation_source"]["id"]
        specification_id = change["specification_source"]["id"]
        implementation = workload.store.source_state("github", implementation_id)
        specification = workload.store.source_state("github", specification_id)
        implementation["objective"] = (
            f"Governing specification issue: #{specification_id}\n"
            f"Approved specification commit: {new_base}"
        )
        specification["objective"] = (
            f"Specification for implementation: #{implementation_id}\n"
            f"Approved exact revision: {new_base}"
        )
        workload.store.cache_source("github", implementation_id, implementation, "fresh")
        workload.store.cache_source("github", specification_id, specification, "fresh")
        change["implementation_source"]["digest"] = source_authority_digest(implementation)
        change["implementation_source"]["body_digest"] = source_body_digest(
            str(implementation["objective"])
        )
        change["specification_source"]["digest"] = source_authority_digest(specification)
        change["specification_source"]["body_digest"] = source_body_digest(
            str(specification["objective"])
        )
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "shared_file_order"


def test_missing_referenced_base_file_and_legacy_absence(workload: WorkloadFixture) -> None:
    missing = copy.deepcopy(workload.snapshot)
    missing["changes"][1]["capability"]["project_marker"] = "missing-project.toml"
    workload.write(missing)
    assert (
        preflight_workload(workload.project, workload.store)["errors"][0]["code"] == "python_marker"
    )

    workload.path.unlink()
    report = preflight_workload(workload.project, workload.store)
    assert report["configured"] is False
    assert report["ok"] is True


def test_git_replace_ref_cannot_substitute_authority_blob(workload: WorkloadFixture) -> None:
    git = GitWorkspace(workload.project)
    manifest = "workloads/manifests/change-00.json"
    original = git.run("rev-parse", f"{workload.base}:{manifest}").stdout.strip()
    replacement_path = workload.project / "replacement-manifest.json"
    replacement_path.write_text(
        '{"scope":"planning-only","files":[],"children":[]}\n', encoding="utf-8"
    )
    replacement = git.run("hash-object", "-w", str(replacement_path)).stdout.strip()
    git.run("replace", original, replacement)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is True, json.dumps(report, sort_keys=True)
    assert report["manifest_blobs"]["change-00"] == original


def test_no_contract_held_task_is_excluded_before_auto_planning(
    workload: WorkloadFixture,
) -> None:
    assert not (workload.project / ".stagemesh" / "contracts" / "task-7.json").exists()

    selection = contract_state(workload.store, workload.project, "task-7", auto_plan=True)

    assert selection.startswith("unplannable:workload_preflight:project_hold")
    with pytest.raises(ContractRejected) as refused:
        bind_task_contract(workload.store, workload.project, "task-7", workload.base)
    assert refused.value.reason == "workload_preflight"


def test_generated_or_expanded_write_scope_must_equal_manifest(
    workload: WorkloadFixture,
) -> None:
    contract_path = workload.project / ".stagemesh" / "contracts" / "task-0.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["allowed_generated_files"] = ["generated/outside-manifest.txt"]
    contract_path.write_text(json.dumps(contract), encoding="utf-8")

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "scope_mismatch"


def test_protected_manifest_path_blocks_queue_wide_admission(
    workload: WorkloadFixture,
) -> None:
    contract_path = workload.project / ".stagemesh" / "contracts" / "task-0.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["protected_files"] = list(contract["allowed_files"])
    contract_path.write_text(json.dumps(contract), encoding="utf-8")

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "contract_admission"


def test_binding_rejects_snapshot_changed_after_selection(
    workload: WorkloadFixture,
) -> None:
    selected_report = preflight_workload(workload.project, workload.store)
    selected = workload_identity(selected_report, "task-0")
    freeze_workload_selection(workload.project, workload.store, "task-0", selected)
    changed = copy.deepcopy(workload.snapshot)
    changed["changes"][0]["scenarios"] += 1
    changed["changes"][1]["scenarios"] -= 1
    workload.write(changed)

    with pytest.raises(ContractRejected) as refused:
        bind_task_contract(workload.store, workload.project, "task-0", workload.base)

    assert refused.value.reason == "workload_preflight"
    assert "selection_changed" in str(refused.value)


def test_binding_requires_selection_for_configured_workload(
    workload: WorkloadFixture,
) -> None:
    with pytest.raises(ContractRejected) as refused:
        bind_task_contract(workload.store, workload.project, "task-0", workload.base)

    assert refused.value.reason == "workload_preflight"
    assert "selection_missing" in str(refused.value)


@pytest.mark.parametrize("boundary", ["contract_refresh", "planning"])
@pytest.mark.parametrize("mutation", ["changed", "missing", "malformed", "removed"])
def test_runner_refuses_stale_selection_before_mutation(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, boundary: str, mutation: str,
) -> None:
    import importlib

    runner = importlib.import_module("stagemesh.run_ready")
    if mutation != "missing":
        selected = workload_identity(preflight_workload(workload.project, workload.store), "task-0")
        freeze_workload_selection(workload.project, workload.store, "task-0", selected)
    if mutation == "changed":
        changed = copy.deepcopy(workload.snapshot)
        changed["changes"][0]["scenarios"] += 1
        changed["changes"][1]["scenarios"] -= 1
        workload.write(changed)
        assert preflight_workload(workload.project, workload.store)["ok"]
    elif mutation == "malformed":
        workload.store.add_audit_event("workload_preflight.selection", {"task_id": "task-0"})
    elif mutation == "removed":
        workload.path.unlink()
    before = list(workload.store.conn.iterdump())

    def forbidden(*args, **kwargs):
        pytest.fail("protected boundary ran with stale or absent workload selection")

    monkeypatch.setattr(runner, "refresh_stale_generated_contract", forbidden)
    monkeypatch.setattr(runner, "create_contract", forbidden)
    monkeypatch.setattr(runner, "load_config", forbidden)
    with pytest.raises(runner.RunReadyRefusal) as refused:
        if boundary == "contract_refresh":
            runner._ensure_contract(workload.store, workload.project, "task-0", True, {}, lambda _: None)
        else:
            runner._enforce_planning_gate(workload.store, workload.project, "task-0", True)
    assert refused.value.reason in {"workload_selection_missing", "workload_selection_changed"}
    assert list(workload.store.conn.iterdump()) == before


@pytest.mark.parametrize("parallel", [False, True])
def test_mutation_after_freeze_refuses_serial_and_parallel_before_autoplan(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, parallel: bool,
) -> None:
    import importlib

    from test_run_ready import _register_workload_task

    admission = importlib.import_module("stagemesh.workload_preflight")
    runner = importlib.import_module("stagemesh.parallel" if parallel else "stagemesh.run_ready")
    _register_workload_task(workload.store, "task-0", "1000")
    contract = workload.project / ".stagemesh/contracts/task-0.json"

    def freeze_then_mutate(*args, **kwargs):
        frozen = freeze_workload_selection(*args, **kwargs)
        changed = copy.deepcopy(workload.snapshot)
        changed["changes"][0]["scenarios"] += 1
        changed["changes"][1]["scenarios"] -= 1
        workload.write(changed)
        contract.unlink()
        return frozen

    def forbidden(*args, **kwargs):
        pytest.fail("contract or coordinator created after workload identity changed")

    monkeypatch.setattr(runner if parallel else admission, "freeze_workload_selection", freeze_then_mutate)
    serial = importlib.import_module("stagemesh.run_ready")
    monkeypatch.setattr(serial, "refresh_stale_generated_contract", forbidden)
    monkeypatch.setattr(serial, "create_contract", forbidden)
    if parallel:
        summary = runner.ParallelRunner(
            workload.store, workload.project, forbidden, concurrency=1,
            poll_seconds=0.01, sweep_worktrees=False,
        ).run()
        result = next(item.summary for item in summary.tasks if item.task_id == "task-0")
    else:
        result = runner.run_ready(workload.store, workload.project, forbidden, task_id="task-0")
    assert result.stop_reason == "REFUSED:workload_selection_changed"
    assert not contract.exists()
    assert workload.store.task_contract("task-0") is None
    assert workload.store.conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
    assert workload.store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0


def test_resume_cannot_replace_frozen_selection(workload: WorkloadFixture) -> None:
    from stagemesh.workload_preflight import WorkloadPreflightError

    selected = workload_identity(preflight_workload(workload.project, workload.store), "task-0")
    freeze_workload_selection(workload.project, workload.store, "task-0", selected)
    before = list(workload.store.conn.iterdump())
    changed = copy.deepcopy(workload.snapshot)
    changed["changes"][0]["scenarios"] += 1
    changed["changes"][1]["scenarios"] -= 1
    workload.write(changed)
    current = workload_identity(preflight_workload(workload.project, workload.store), "task-0")
    reopened = Store(workload.store.db_path)
    try:
        with pytest.raises(WorkloadPreflightError) as refused:
            freeze_workload_selection(workload.project, reopened, "task-0", current)
        assert refused.value.code == "workload_selection_changed"
        assert list(reopened.conn.iterdump()) == before
    finally:
        reopened.close()


@pytest.mark.parametrize("boundary", ["implementation", "subprocess", "pool", "review", "review_adapter", "planning", "challenge"])
def test_dispatch_boundaries_refuse_changed_selection_without_side_effects(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    from stagemesh.config import load_config
    from stagemesh.execution import SubprocessExecutor
    from stagemesh.planning_execution import (
        PlanningExecutionError,
        _run_planning_candidates,
        ensure_executed_planning,
    )
    from stagemesh.provider_pool import PooledExecutor, ProviderPool
    from stagemesh.providers import RuntimeCommandAdapter
    from stagemesh.review import Reviewer
    from stagemesh.workload_preflight import WorkloadPreflightError

    selected = workload_identity(preflight_workload(workload.project, workload.store), "task-0")
    freeze_workload_selection(workload.project, workload.store, "task-0", selected)
    changed = copy.deepcopy(workload.snapshot)
    changed["changes"][0]["scenarios"] += 1
    changed["changes"][1]["scenarios"] -= 1
    workload.write(changed)
    before = list(workload.store.conn.iterdump())
    adapter = RuntimeCommandAdapter("synthetic", ("never-run",))

    def forbidden(*args, **kwargs):
        pytest.fail("provider readiness or process reached with stale authority")

    monkeypatch.setattr(RuntimeCommandAdapter, "check_stage_capacity", forbidden)
    monkeypatch.setattr("stagemesh.providers._launch_provider_process", forbidden)
    args = (workload.store, "task-0", None, workload.project)
    calls = {
        "implementation": lambda: adapter.execute(*args),
        "subprocess": lambda: SubprocessExecutor(["never-run"]).run(*args),
        "pool": lambda: PooledExecutor(ProviderPool([adapter], {"IMPLEMENT": (adapter.name,)})).run(*args),
        "review": lambda: Reviewer(adapter=adapter).review(workload.store, "task-0", workload.base, workload.project),
        "review_adapter": lambda: adapter.review_candidate("", workload.project, workload.base, store=workload.store, task_id="task-0"),
        "planning": lambda: ensure_executed_planning(workload.store, workload.project, "task-0", "digest", "{}", workload.base, load_config(workload.project)),
        "challenge": lambda: _run_planning_candidates(workload.store, workload.project, "task-0", workload.base, [adapter], "challenge", "", forbidden, protocol_role="challenger", pool=None),
    }
    with pytest.raises((WorkloadPreflightError, PlanningExecutionError)) as refused:
        calls[boundary]()
    assert refused.value.code == "workload_selection_changed"
    assert list(workload.store.conn.iterdump()) == before


@pytest.mark.parametrize("boundary", ["claim", "implementation"])
def test_coordinator_rechecks_selection_after_approval_and_claim(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    from test_run_ready import _register_workload_task

    from stagemesh.coordinator import Coordinator

    _register_workload_task(workload.store, "task-0", "1000")
    with workload.store.conn:
        workload.store.conn.execute("UPDATE tasks SET stage='IMPLEMENT' WHERE id='task-0'")
    selected = workload_identity(preflight_workload(workload.project, workload.store), "task-0")
    freeze_workload_selection(workload.project, workload.store, "task-0", selected)
    coordinator = Coordinator(workload.store, workload.project)
    original_claim = workload.store.acquire_claim

    def mutate():
        changed = copy.deepcopy(workload.snapshot)
        changed["changes"][0]["scenarios"] += 1
        changed["changes"][1]["scenarios"] -= 1
        workload.write(changed)

    def approved(*args, **kwargs):
        if boundary == "claim":
            mutate()
        return False

    def claim(*args, **kwargs):
        result = original_claim(*args, **kwargs)
        if boundary == "implementation":
            mutate()
        else:
            pytest.fail("claim acquired after authority changed")
        return result

    def forbidden(*args, **kwargs):
        pytest.fail("implementation dispatched after authority changed")

    monkeypatch.setattr(coordinator, "_approval_refused", approved)
    monkeypatch.setattr(workload.store, "acquire_claim", claim)
    monkeypatch.setattr(coordinator.executor, "run", forbidden)
    assert coordinator._advance_task("task-0") == 0
    assert coordinator.last_execution_refusals[0]["reason_code"] == "workload_selection_changed"
    task = workload.store.get_task("task-0")
    assert task["status"] == "OPEN" and task["stage"] == "IMPLEMENT"
    assert workload.store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0


def test_custom_reviewer_cannot_retry_after_authority_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_review_terminalization import TASK, _project_with_candidate

    from stagemesh.review import Reviewer
    from stagemesh.workload_preflight import WorkloadPreflightError

    project, store, candidate = _project_with_candidate(tmp_path)
    report = {
        "configured": True, "ok": True, "snapshot_digest": "a" * 64,
        "base_revision": "b" * 40,
        "admissions": {TASK: {"change_id": "c", "status": "READY", "files": ["README.md"],
                              "operations": [{"path": "README.md", "operation": "modify"}]}},
        "manifest_blobs": {"c": "d" * 40},
    }
    monkeypatch.setattr("stagemesh.workload_preflight.preflight_workload", lambda *args, **kwargs: copy.deepcopy(report))
    freeze_workload_selection(project, store, TASK, workload_identity(report, TASK))
    calls = []

    class Adapter:
        name = "reviewer"

        def review(self, prompt):
            calls.append(report["snapshot_digest"])
            report["snapshot_digest"] = "e" * 64
            return json.dumps({"decision": "REVIEW_INCOMPLETE", "reason": "retry"})

    try:
        with pytest.raises(WorkloadPreflightError) as refused:
            Reviewer(adapter=Adapter(), require_independent=True).review(store, TASK, candidate, project)
        assert refused.value.code == "workload_selection_changed"
        assert calls == ["a" * 64]
        assert store.conn.execute("SELECT COUNT(*) FROM executions WHERE status='RUNNING'").fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize("conflicting", [False, True])
def test_frozen_history_cannot_be_replaced_by_a_later_receipt(
    workload: WorkloadFixture, conflicting: bool,
) -> None:
    from stagemesh.workload_preflight import WorkloadPreflightError, require_frozen_workload_selection

    selected = workload_identity(preflight_workload(workload.project, workload.store), "task-0")
    freeze_workload_selection(workload.project, workload.store, "task-0", selected)
    if conflicting:
        changed = copy.deepcopy(workload.snapshot)
        changed["changes"][0]["scenarios"] += 1
        changed["changes"][1]["scenarios"] -= 1
        workload.write(changed)
    current = workload_identity(preflight_workload(workload.project, workload.store), "task-0")
    workload.store.add_audit_event("workload_preflight.selection", {"task_id": "task-0", **current})
    reopened = Store(workload.store.db_path)
    try:
        if conflicting:
            with pytest.raises(WorkloadPreflightError, match="conflicting"):
                require_frozen_workload_selection(workload.project, reopened, "task-0")
            with pytest.raises(WorkloadPreflightError, match="conflicting"):
                freeze_workload_selection(workload.project, reopened, "task-0", current)
        else:
            require_frozen_workload_selection(workload.project, reopened, "task-0")
            freeze_workload_selection(workload.project, reopened, "task-0", current)
            assert reopened.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='workload_preflight.selection'").fetchone()[0] == 2
    finally:
        reopened.close()


@pytest.mark.parametrize("stage", ["IMPLEMENT", "REVIEW"])
def test_pool_stops_readiness_when_first_probe_changes_authority(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    from stagemesh.provider_pool import PooledExecutor, ProviderPool
    from stagemesh.providers import RuntimeCommandAdapter
    from stagemesh.workload_preflight import WorkloadPreflightError

    selected = workload_identity(preflight_workload(workload.project, workload.store), "task-0")
    freeze_workload_selection(workload.project, workload.store, "task-0", selected)
    calls = []

    def capacity(adapter, capability):
        calls.append(adapter.name)
        changed = copy.deepcopy(workload.snapshot)
        changed["changes"][0]["scenarios"] += 1
        changed["changes"][1]["scenarios"] -= 1
        workload.write(changed)
        return "AVAILABLE"

    monkeypatch.setattr(RuntimeCommandAdapter, "check_stage_capacity", capacity)
    adapters = [RuntimeCommandAdapter(name, ("never-run",)) for name in ("first", "second")]
    pool = ProviderPool(adapters, {stage: ("first", "second")})
    with pytest.raises(WorkloadPreflightError) as refused:
        if stage == "IMPLEMENT":
            PooledExecutor(pool).run(workload.store, "task-0", None, workload.project)
        else:
            pool.review_adapter(workload.store, "task-0", workload.base, None, project=workload.project)
    assert refused.value.code == "workload_selection_changed"
    assert calls == ["first"]
    assert workload.store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0


@pytest.mark.parametrize("runtime", [False, True])
def test_tool_setup_refuses_workload_changed_by_initial_attempt(
    setup_guard_workload: WorkloadFixture, tmp_path: Path, runtime: bool,
) -> None:
    import sys

    from test_run_ready import _register_workload_task

    from stagemesh.execution import SubprocessExecutor
    from stagemesh.providers import RuntimeCommandAdapter
    from stagemesh.workload_preflight import WorkloadPreflightError

    workload = setup_guard_workload
    _register_workload_task(workload.store, "task-0", "1000")
    selected = workload_identity(preflight_workload(workload.project, workload.store), "task-0")
    freeze_workload_selection(workload.project, workload.store, "task-0", selected)
    script = tmp_path / "synthetic-provider.py"
    script.write_text(
        "import json,pathlib,sys\nsys.stdin.read()\n"
        f"p=pathlib.Path({str(workload.path)!r})\ns=json.loads(p.read_text())\n"
        "s['changes'][0]['scenarios']+=1\ns['changes'][1]['scenarios']-=1\n"
        "p.write_text(json.dumps(s))\nprint('No module named x',file=sys.stderr)\nsys.exit(1)\n",
        encoding="utf-8",
    )
    marker = tmp_path / "SETUP_RAN"
    # Protected dispatch requires a stable repository identity before launching.
    _write(workload.project, ".stagemesh/config.json", json.dumps({"github": {"owner": "fixture", "repo": "workload"}}))
    setup = (sys.executable, "-c", f"from pathlib import Path;Path({str(marker)!r}).write_text('ran')")
    command = (sys.executable, str(script))
    executor = (
        RuntimeCommandAdapter("test-provider", command, recovery_setup_actions=(("missing_dependency", setup),))
        if runtime else SubprocessExecutor(list(command), recovery_setup_actions={"missing_dependency": list(setup)})
    )
    from test_provider_acceptance import _dispatch_receipt

    _dispatch_receipt(workload.store, executor)
    with pytest.raises(WorkloadPreflightError) as refused:
        executor.run(workload.store, "task-0", None, workload.project)
    assert refused.value.code == "workload_selection_changed"
    updated = json.loads(workload.path.read_text(encoding="utf-8"))
    assert [change["scenarios"] for change in updated["changes"]] == [6, 4]
    assert not marker.exists()
    assert preflight_workload(workload.project, workload.store)["ok"]
    assert workload.store.conn.execute("SELECT COUNT(*) FROM executions WHERE actor LIKE '%:tool-recovery-setup'").fetchone()[0] == 0


def test_governed_window_preview_selects_fresh_task_without_freezing_or_readiness(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from test_run_ready import _register_workload_task

    from stagemesh.config import load_config
    from stagemesh.run_window import WindowOptions, _governed_window_planning_block, select_tasks

    _register_workload_task(workload.store, "task-0", "1000")
    config = replace(load_config(workload.project), governance_profile="governed-sdd")
    monkeypatch.setattr("stagemesh.planning_execution.governed_planning_pool", lambda *args, **kwargs: object())

    def forbidden(*args, **kwargs):
        pytest.fail("fresh queue preview must defer task readiness until the runner freezes selection")

    monkeypatch.setattr("stagemesh.planning_execution.governed_pickup_error", forbidden)
    blocked = _governed_window_planning_block(workload.store, workload.project, config, WindowOptions(), lambda _: workload.base)
    before = list(workload.store.conn.iterdump())
    selected, skipped = select_tasks(
        workload.store, attempted=set(), limit=1, only=["task-0"],
        project=workload.project, planning_block=blocked,
    )
    assert selected == ["task-0"] and skipped == {}
    assert list(workload.store.conn.iterdump()) == before


def test_explicit_planning_roles_recheck_authority_between_readiness_probes(
    workload: WorkloadFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from test_run_ready import _register_workload_task

    from stagemesh.config import load_config
    from stagemesh.planning_execution import PlanningExecutionError, ensure_executed_planning
    from stagemesh.providers import RuntimeCommandAdapter

    _register_workload_task(workload.store, "task-0", "1000")
    selected = workload_identity(preflight_workload(workload.project, workload.store), "task-0")
    freeze_workload_selection(workload.project, workload.store, "task-0", selected)
    config = replace(load_config(workload.project), planner_provider="first", challenger_provider="second")
    adapters = [RuntimeCommandAdapter(name, (name,)) for name in ("first", "second")]
    monkeypatch.setattr("stagemesh.planning_execution.adapters_from_config", lambda _: adapters)
    calls = []

    def capacity(adapter, capability):
        calls.append(adapter.name)
        changed = copy.deepcopy(workload.snapshot)
        changed["changes"][0]["scenarios"] += 1
        changed["changes"][1]["scenarios"] -= 1
        workload.write(changed)
        return "AVAILABLE"

    monkeypatch.setattr(RuntimeCommandAdapter, "check_stage_capacity", capacity)
    with pytest.raises(PlanningExecutionError) as refused:
        ensure_executed_planning(workload.store, workload.project, "task-0", "c" * 64, "{}", workload.base, config)
    assert refused.value.code == "workload_selection_changed"
    assert calls == ["first"]
    assert workload.store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0


def test_frozen_selection_survives_store_reopen(workload: WorkloadFixture) -> None:
    with workload.store.conn:
        workload.store.conn.execute(
            "INSERT INTO tasks(id, title, stage, status, source, source_id, project, created_at, updated_at) "
            "VALUES ('task-0', 'task task-0', 'PLAN', 'OPEN', 'github', '1000', NULL, 1, 1)"
        )
    report = preflight_workload(workload.project, workload.store)
    selected = workload_identity(report, "task-0")
    freeze_workload_selection(workload.project, workload.store, "task-0", selected)
    reopened = Store(workload.store.db_path)
    reopened.migrate()

    try:
        bound = bind_task_contract(reopened, workload.project, "task-0", workload.base)
        assert bound.baseline_sha == workload.base
    finally:
        reopened.close()


def test_structured_specification_pin_cannot_be_satisfied_by_historical_prose(
    workload: WorkloadFixture,
) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    binding = snapshot["changes"][0]["specification_source"]
    state = workload.store.source_state("github", binding["id"])
    state["objective"] = (
        "Specification for implementation: #1000\n"
        f"Approved exact revision: {'f' * 40}\n"
        f"Historical note only: {workload.base}"
    )
    workload.store.cache_source("github", binding["id"], state, "fresh")
    binding["body_digest"] = source_body_digest(str(state["objective"]))
    binding["digest"] = source_authority_digest(state)
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "source_pin"


def test_malformed_capability_returns_typed_failure(workload: WorkloadFixture) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    snapshot["changes"][6]["capability"]["checkpoints"]["validation"] = ["not", "a", "path"]
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "recovery_identity"


def test_migration_rejects_nonlocal_or_destructive_command(workload: WorkloadFixture) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    command = snapshot["changes"][5]["capability"]["commands"]["migration"]
    command["argv"].append("--drop-all")
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "command_argument"


def test_command_rejects_undeclared_traversal_argument(workload: WorkloadFixture) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    snapshot["changes"][0]["capability"]["command"]["argv"].append(
        "../../outside.test.js"
    )
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "typescript_command"


def test_command_rejects_undeclared_bare_filename(workload: WorkloadFixture) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    snapshot["changes"][0]["capability"]["command"]["argv"].append(
        "outside.test.js"
    )
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "typescript_command"


def test_command_rejects_undeclared_extensionless_filename(
    workload: WorkloadFixture,
) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    command = snapshot["changes"][0]["capability"]["command"]
    command["argv"].append("Makefile")
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "typescript_command"


@pytest.mark.parametrize("argument", ["--config=Makefile", "--test", "--alternate-test"])
def test_command_rejects_embedded_repeated_or_alternate_fixed_argument(
    workload: WorkloadFixture, argument: str
) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    snapshot["changes"][0]["capability"]["command"]["argv"].append(argument)
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "typescript_command"


def test_command_rejects_nonexecutable_project_file(workload: WorkloadFixture) -> None:
    snapshot = copy.deepcopy(workload.snapshot)
    snapshot["changes"][0]["capability"]["command"]["argv"][0] = "web/index.html"
    workload.write(snapshot)

    report = preflight_workload(workload.project, workload.store)

    assert report["ok"] is False
    assert report["errors"][0]["code"] == "command_executable"


def test_all_task_types_fail_when_exact_base_evidence_disappears(
    workload: WorkloadFixture,
) -> None:
    mutations = [
        (0, lambda item: item.update(focused_test="missing/ts.test.js"), "capability_path"),
        (1, lambda item: item.update(project_marker="missing-pyproject.toml"), "python_marker"),
        (
            2,
            lambda item: item["route_files"].update({"/": "missing/index.html"}),
            "capability_path",
        ),
        (3, lambda item: item.update(step="Missing exact-head step"), "workflow_evidence"),
        (
            4,
            lambda item: item["packages"].__setitem__(1, "missing/package.json"),
                "multi_package",
        ),
        (5, lambda item: item.update(profile="missing/migration.json"), "migration_profile"),
        (
            6,
            lambda item: item["checkpoints"].update({"validation": "missing/checkpoint.json"}),
            "capability_path",
        ),
    ]
    for index, mutate, code in mutations:
        snapshot = copy.deepcopy(workload.snapshot)
        capability = snapshot["changes"][index]["capability"]
        mutate(capability)
        if index == 0:
            capability["command"]["argv"][-1] = capability["focused_test"]
            capability["command"]["targets"] = [capability["focused_test"]]
        if index == 4:
            capability["dependency_order"][1] = capability["packages"][1]
            capability["commands"][1]["argv"][-1] = capability["packages"][1]
            capability["commands"][1]["targets"] = [capability["packages"][1]]
        workload.write(snapshot)
        report = preflight_workload(workload.project, workload.store)
        assert report["ok"] is False
        assert report["errors"][0]["code"] == code


def test_candidate_operations_must_match_manifest(tmp_path: Path) -> None:
    project = tmp_path / "operations"
    project.mkdir()
    git = GitWorkspace(project)
    git.init_if_needed()
    git.run("config", "user.email", "test@example.invalid")
    git.run("config", "user.name", "StageMesh Test")
    _write(project, "README.md", "base\n")
    base = git.commit_all("base")
    _write(project, "created.txt", "candidate\n")
    candidate = git.commit_all("candidate")

    assert candidate_operation_problem(project, base, candidate, {"created.txt": "create"}) is None
    assert "requires modify" in str(
        candidate_operation_problem(project, base, candidate, {"created.txt": "modify"})
    )
    assert "outside" in str(
        candidate_operation_problem(project, base, candidate, {"README.md": "modify"})
    )


def test_selection_and_binding_share_held_workload_refusal(workload: WorkloadFixture) -> None:
    held = workload.snapshot["changes"][7]
    task_id = held["task_id"]
    manifest = parse_scope_manifest(
        (workload.project / held["manifest_path"]).read_text(encoding="utf-8")
    )
    _write(
        workload.project,
        f".stagemesh/contracts/{task_id}.json",
        json.dumps(
            {
                "objective": "held task",
                "explicit": True,
                "allowed_files": [path for path, _operation in manifest.files],
                "required_tests": [{"name": "aggregate", "command": ["python", "-c", "pass"]}],
            }
        ),
    )

    selection = contract_state(workload.store, workload.project, str(task_id), auto_plan=False)
    assert selection.startswith("unplannable:workload_preflight:project_hold")
    with pytest.raises(ContractRejected) as refused:
        bind_task_contract(workload.store, workload.project, str(task_id), workload.base)
    assert refused.value.reason == "workload_preflight"


def test_run_window_blocks_before_provider_refresh(workload: WorkloadFixture) -> None:
    invalid = copy.deepcopy(workload.snapshot)
    invalid["expected"]["children"] = 88
    workload.write(invalid)
    called = False

    def providers(*args: object, **kwargs: object) -> run_window.Check:
        nonlocal called
        called = True
        raise AssertionError("provider readiness must not run")

    options = run_window.WindowOptions(integration_mode="local")
    config = cli_module.load_config(workload.project)
    fresh = RuntimeFreshness(
        running_from="src", running_from_source=True, installed_cli="x", source_cli="y"
    )
    checks, _ = run_window.preflight(
        workload.store,
        workload.project,
        config,
        options,
        base_ref="refs/heads/main",
        runtime=fresh,
        provider_check=providers,
        recover=False,
    )

    assert called is False
    assert next(check for check in checks if check.name == "workload_preflight").ok is False


def test_read_only_cli_reports_same_digest_without_ledger_writes(
    workload: WorkloadFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    before = workload.store.conn.execute("SELECT COUNT(*) FROM source_cache").fetchone()[0]
    expected = preflight_workload(workload.project, workload.store)["snapshot_digest"]

    exit_code = main(["--project", str(workload.project), "workload-preflight", "--json"])

    payload = json.loads(capsys.readouterr().out)
    after = workload.store.conn.execute("SELECT COUNT(*) FROM source_cache").fetchone()[0]
    assert exit_code == 0
    assert payload["snapshot_digest"] == expected
    assert after == before


def test_scope_manifest_strict_shapes_and_paths() -> None:
    assert parse_scope_manifest(
        '{"scope":"delegated","files":[],"children":["child-1"]}'
    ).children == ("child-1",)
    assert (
        parse_scope_manifest('{"scope":"planning-only","files":[],"children":[]}').kind
        == "planning-only"
    )
    with pytest.raises(ScopeManifestError):
        parse_scope_manifest(
            '{"scope":"direct","files":[{"path":"src/**","operation":"modify"}],"children":[]}'
        )
    with pytest.raises(ScopeManifestError):
        parse_scope_manifest(
            '{"scope":"direct","files":[{"path":"../escape.py","operation":"create"}],"children":[]}'
        )
    for path in ("NUL", "con.txt", "aux/file.py", "COM1.log", "nested/Lpt9.json"):
        with pytest.raises(ScopeManifestError):
            parse_scope_manifest(
                json.dumps(
                    {
                        "scope": "direct",
                        "files": [{"path": path, "operation": "create"}],
                        "children": [],
                    }
                )
            )


@pytest.mark.parametrize('same_connection', [False, True])
def test_verifier_refuses_source_records_combined_across_atomic_publication(setup_guard_workload, monkeypatch, same_connection):
    fixture = setup_guard_workload
    reader = fixture.store
    writer = reader if same_connection else Store(reader.db_path)
    change = fixture.snapshot['changes'][-1]
    implementation_id = change['implementation_source']['id']
    specification_id = change['specification_source']['id']
    implementation = reader.source_state('github', implementation_id)
    specification = reader.source_state('github', specification_id)
    writer.cache_source('github', specification_id, {**specification, 'revision': 'other'}, 'OPEN')
    assert not preflight_workload(fixture.project, reader)['ok']
    original = reader.source_state
    published = []

    def read(source, source_id):
        value = original(source, source_id)
        if source_id == implementation_id and not published:
            published.append(True)
            with writer.conn.atomic():
                writer.cache_source('github', implementation_id, {**implementation, 'revision': 'other'}, 'OPEN')
                writer.cache_source('github', specification_id, specification, 'OPEN')
        return value

    try:
        monkeypatch.setattr(reader, 'source_state', read)
        report = preflight_workload(fixture.project, reader)
        assert published
        assert not report['ok'], 'no complete published source epoch supports this authority'
        assert report['errors'][0]['code'] == 'source_snapshot_changed'
        monkeypatch.undo()
        assert not preflight_workload(fixture.project, reader)['ok']
    finally:
        if not same_connection:
            writer.close()


def test_manifest_audit_reuses_immutable_reads_and_refuses_a_changed_blob(tmp_path, monkeypatch):
    from stagemesh.git import GitWorkspace
    from stagemesh.scope_manifest import ScopeManifestError, ScopeManifestReader

    git = GitWorkspace(tmp_path)
    git.init_if_needed()
    git.run("config", "user.name", "Workload Fixture")
    git.run("config", "user.email", "fixture@example.test")
    paths = ("scope first.json", "scope-second.json")
    for path in paths:
        (tmp_path / path).write_text('{"scope":"planning-only"}', encoding="utf-8")
    original = git.commit_all("Record authority manifests")
    run = GitWorkspace.run
    calls = []

    def recorded(workspace, *args, **kwargs):
        calls.append(args)
        return run(workspace, *args, **kwargs)

    monkeypatch.setattr(GitWorkspace, "run", recorded)
    reader = ScopeManifestReader(tmp_path, original, paths)
    assert reader.has_ancestor(original)
    assert [reader.read(original, path).kind for path in paths] == ["planning-only"] * 2
    assert sum("merge-base" in call for call in calls) == 1
    tree_calls = [call for call in calls if "ls-tree" in call]
    assert len(tree_calls) == 1 and tree_calls[0][-2:] == paths

    (tmp_path / paths[1]).write_text('{"scope":"planning-only","files":[]}', encoding="utf-8")
    changed = git.commit_all("Alter one authority manifest")
    reader = ScopeManifestReader(tmp_path, changed, paths)
    assert reader.read(original, paths[0]).kind == "planning-only"
    with pytest.raises(ScopeManifestError, match="changed after its authority revision"):
        reader.read(original, paths[1])
