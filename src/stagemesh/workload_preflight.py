"""Queue-wide, provider-free admission and capability preflight."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from .contracts import (
    ChangeContract,
    ContractError,
    contract_admission_problem,
    parse_contract,
    task_contract_path,
)
from .git import GitError, GitWorkspace
from .scope_manifest import ScopeManifest, ScopeManifestError, literal_path, read_scope_manifest


class SourceStateStore(Protocol):
    def source_state(self, source: str, source_id: str) -> dict[str, object]: ...


DEFAULT_SNAPSHOT = Path(".stagemesh/workload-preflight.json")
TASK_TYPES = (
    "typescript-node",
    "python-api",
    "ui-browser",
    "workflow",
    "multi-package",
    "data-migration",
    "recovery",
)
AUTHORITY_STATES = frozenset({"READY", "ACCEPTED", "PROJECT-HOLD", "HISTORICAL"})
CHILD_STATES = frozenset({"ACTIVE-DIRECT", "REGISTERED-PROJECT-HOLD", "HISTORICAL", "DRAFT"})
_REVISION = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_MAX_SNAPSHOT_BYTES = 2_000_000
_MAX_CHANGES = 512
_MAX_CHILDREN = 2048
_SELECTION_EVENT = "workload_preflight.selection"


class WorkloadPreflightError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SourceBinding:
    source_id: str
    revision: str
    body_digest: str
    digest: str


@dataclass(frozen=True)
class ChangeRecord:
    change_id: str
    kind: str
    task_id: str | None
    implementation: SourceBinding
    specification: SourceBinding
    spec_pin: str
    manifest_revision: str
    manifest_path: str
    authority: str
    hold_reason: str | None
    dependencies: tuple[str, ...]
    scenarios: int
    task_type: str | None
    capability: Mapping[str, object] | None


@dataclass(frozen=True)
class ChildRecord:
    change_id: str
    parent_id: str
    state: str
    implementation: SourceBinding | None
    active_change_id: str | None


def source_authority_digest(state: Mapping[str, object]) -> str:
    """Digest the complete cached source state; no snapshot field can relax it."""
    canonical = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def source_body_digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def preflight_workload(
    project: Path,
    store: SourceStateStore,
    snapshot_path: Path | None = None,
    *,
    required: bool = False,
) -> dict[str, object]:
    root = Path(project).resolve()
    path = _snapshot_path(root, snapshot_path)
    if not path.is_file():
        if required:
            return _failure(path, "snapshot_missing", "workload snapshot is missing")
        return {
            "configured": False,
            "ok": True,
            "status": "not-configured",
            "snapshot": path.relative_to(root).as_posix()
            if path.is_relative_to(root)
            else str(path),
            "provider_calls": 0,
            "network_calls": 0,
            "task_commands_run": 0,
        }
    try:
        snapshot, snapshot_digest = _read_snapshot(path)
        epoch = _source_read_epoch(store)
        report = _audit(root, store, snapshot, snapshot_digest)
        if _source_read_epoch(store) != epoch:
            raise WorkloadPreflightError(
                "source_snapshot_changed", "source authority changed during workload verification"
            )
        report["snapshot"] = (
            path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
        )
        return report
    except WorkloadPreflightError as exc:
        return _failure(path, exc.code, str(exc), root)
    except (AttributeError, KeyError, TypeError) as exc:
        return _failure(
            path,
            "snapshot_validation",
            f"workload snapshot contains malformed validation data ({type(exc).__name__})",
            root,
        )


def _source_read_epoch(store: SourceStateStore) -> tuple[int, int] | None:
    """Detect cross-connection commits and same-connection writes during a read."""
    connection = getattr(store, "conn", None)
    if not isinstance(connection, sqlite3.Connection):
        return None
    return connection.execute("PRAGMA data_version").fetchone()[0], connection.total_changes


def task_admission_problem(
    project: Path,
    store: SourceStateStore,
    task_id: str,
    contract: ChangeContract | None = None,
    report: Mapping[str, object] | None = None,
) -> str | None:
    report = report or preflight_workload(project, store)
    if not report.get("configured"):
        return None
    if not report.get("ok"):
        errors = report.get("errors", [])
        first = (
            errors[0]
            if isinstance(errors, list) and errors
            else {"code": "invalid", "message": "invalid workload"}
        )
        return f"workload_preflight:{first.get('code')}: {first.get('message')}"
    admissions = report.get("admissions", {})
    if not isinstance(admissions, dict) or task_id not in admissions:
        return "workload_preflight:task_unregistered: task is absent from the immutable workload snapshot"
    row = admissions[task_id]
    if not isinstance(row, dict) or row.get("status") != "READY":
        reason = (
            row.get("reason", "task is not ready") if isinstance(row, dict) else "task is not ready"
        )
        return f"workload_preflight:project_hold: {reason}"
    if contract is not None:
        expected = row.get("files")
        if not isinstance(expected, list) or tuple(expected) != _contract_write_scope(contract):
            return "workload_preflight:scope_mismatch: contract files differ from the immutable manifest"
    return None


def workload_identity(report: Mapping[str, object], task_id: str) -> dict[str, str] | None:
    """Return the immutable workload identity selected for one executable task."""
    if not report.get("configured"):
        return None
    admissions = report.get("admissions")
    row = admissions.get(task_id) if isinstance(admissions, dict) else None
    manifests = report.get("manifest_blobs")
    change_id = row.get("change_id") if isinstance(row, dict) else None
    manifest_blob = manifests.get(change_id) if isinstance(manifests, dict) else None
    values = {
        "snapshot_digest": report.get("snapshot_digest"),
        "base_revision": report.get("base_revision"),
        "change_id": change_id,
        "manifest_blob": manifest_blob,
    }
    if not all(isinstance(value, str) and value for value in values.values()):
        return None
    return {key: str(value) for key, value in values.items()}


def freeze_workload_selection(
    project: Path,
    store: SourceStateStore,
    task_id: str,
    selected: Mapping[str, object] | None,
) -> dict[str, str] | None:
    """Persist the selected queue identity before planning, claiming, or provider work."""
    existing = _frozen_selection_rows(store, task_id)
    if existing:
        require_frozen_workload_selection(project, store, task_id)
    report = preflight_workload(project, store)
    if not report.get("configured"):
        return None
    problem = task_admission_problem(project, store, task_id, report=report)
    if problem:
        raise WorkloadPreflightError("selection_admission", problem)
    current = workload_identity(report, task_id)
    if current is None or selected is None or dict(selected) != current:
        raise WorkloadPreflightError(
            "selection_changed",
            "workload snapshot, base, task mapping, or manifest changed after selection",
        )
    add_event = getattr(store, "add_audit_event", None)
    if not callable(add_event):
        raise WorkloadPreflightError(
            "selection_store", "workload selection cannot be persisted by this store"
        )
    if not existing:
        add_event(_SELECTION_EVENT, {"task_id": task_id, **current})
    return current


def _frozen_selection_rows(store: SourceStateStore, task_id: str):
    connection = getattr(store, "conn", None)
    if connection is None:
        return []
    return connection.execute(
        "SELECT payload FROM audit_events WHERE event_type=? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
        "ORDER BY created_at DESC, rowid DESC",
        (_SELECTION_EVENT, task_id),
    ).fetchall()


def workload_selection_recorded(store: SourceStateStore, task_id: str) -> bool:
    """Whether this task has prior frozen authority, even if that history is invalid."""
    return bool(_frozen_selection_rows(store, task_id))


def frozen_workload_selection_problem(
    project: Path,
    store: SourceStateStore,
    task_id: str,
    report: Mapping[str, object] | None = None,
) -> str | None:
    """Require binding to use the exact queue identity frozen by task selection."""
    report = report if report is not None else preflight_workload(project, store)
    rows = _frozen_selection_rows(store, task_id)
    # Deleting the snapshot cannot turn a previously governed task into a legacy task.
    if not report.get("configured") and not rows:
        return None
    if not rows:
        return "workload_preflight:selection_missing: task has no frozen workload selection"
    fields = {"task_id", "snapshot_digest", "base_revision", "change_id", "manifest_blob"}
    frozen = None
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (KeyError, TypeError, ValueError):
            payload = None
        if (not isinstance(payload, dict) or set(payload) != fields
                or not all(isinstance(value, str) and value for value in payload.values())):
            return "workload_preflight:selection_missing: task has a malformed frozen workload selection"
        if frozen is not None and payload != frozen:
            return "workload_preflight:selection_changed: conflicting frozen workload selection history"
        frozen = payload
    current = workload_identity(report, task_id)
    if not report.get("ok") or current is None:
        return "workload_preflight:selection_changed: selected workload is missing or no longer valid"
    expected = {"task_id": task_id, **current}
    if frozen != expected:
        return (
            "workload_preflight:selection_changed: workload snapshot, base, task mapping, "
            "or manifest changed after selection"
        )
    return None


def require_frozen_workload_selection(project: Path, store: SourceStateStore, task_id: str) -> None:
    """Re-read authority at every protected boundary without mutating prior evidence."""
    problem = frozen_workload_selection_problem(project, store, task_id)
    if problem is not None:
        code = "workload_selection_missing" if ":selection_missing:" in problem else "workload_selection_changed"
        raise WorkloadPreflightError(code, problem)


def candidate_admission_problem(
    project: Path,
    store: SourceStateStore,
    task_id: str,
    baseline_sha: str | None,
    candidate_sha: str,
) -> str | None:
    report = preflight_workload(project, store)
    if not report.get("configured"):
        return None
    problem = task_admission_problem(project, store, task_id, report=report)
    if problem:
        return problem
    admissions = report.get("admissions", {})
    row = admissions.get(task_id) if isinstance(admissions, dict) else None
    operations = row.get("operations") if isinstance(row, dict) else None
    if not isinstance(operations, list):
        return "workload_preflight:operations_missing: immutable operations are unavailable"
    expected: dict[str, str] = {}
    for item in operations:
        if (
            not isinstance(item, dict)
            or set(item) != {"path", "operation"}
            or not isinstance(item.get("path"), str)
            or not isinstance(item.get("operation"), str)
        ):
            return "workload_preflight:operations_invalid: immutable operations are malformed"
        expected[str(item["path"])] = str(item["operation"])
    from .scoped_validation import candidate_operation_problem

    return candidate_operation_problem(project, baseline_sha, candidate_sha, expected)


def candidate_workflow_findings(
    project: Path, store: SourceStateStore, task_id: str,
    baseline_sha: str | None, candidate_sha: str,
) -> list[dict[str, object]]:
    """Check the declared static route in the exact candidate, not hosted execution."""
    report = preflight_workload(project, store)
    problem = frozen_workload_selection_problem(project, store, task_id, report)
    problem = problem or task_admission_problem(project, store, task_id, report=report)
    if problem:
        raise WorkloadPreflightError("workflow_selection", problem)
    if not report.get("configured"):
        return []
    selected = workload_identity(report, task_id)
    if selected is None or selected["base_revision"] != baseline_sha:
        raise WorkloadPreflightError("workflow_selection", "workflow baseline differs from selection")
    snapshot, digest = _read_snapshot(_snapshot_path(project, None))
    if digest != selected["snapshot_digest"]:
        raise WorkloadPreflightError("workflow_selection", "workflow snapshot changed during validation")
    change = next(item for item in _changes(snapshot["changes"]) if item.task_id == task_id)
    if change.task_type != "workflow":
        return []
    assert change.capability is not None
    capability = change.capability
    workflow = str(capability["workflow"])
    admissions = report["admissions"]
    assert isinstance(admissions, dict)
    operations = admissions[task_id]["operations"]
    findings = _candidate_workflow_route(project, candidate_sha, workflow, capability, selected)
    if findings and not any(item["path"] == workflow and item["operation"] in {"create", "modify"} for item in operations):
        raise WorkloadPreflightError("workflow_scope", "declared workflow has no writable repair scope")
    return findings


def _candidate_workflow_route(
    project: Path, candidate_sha: str, workflow: str,
    capability: Mapping[str, object], selected: dict[str, str],
) -> list[dict[str, object]]:
    _revision(candidate_sha, "workflow candidate")
    git = GitWorkspace(project)
    resolved = git.run("--no-replace-objects", "rev-parse", "--verify", f"{candidate_sha}^{{commit}}").stdout.strip()
    if resolved != candidate_sha:
        raise WorkloadPreflightError("workflow_candidate", "workflow candidate is not an exact commit")
    try:
        body = _base_text(project, candidate_sha, workflow, "workflow_missing")
    except WorkloadPreflightError:
        body = ""
    job, step, head_ref = (str(capability[key]) for key in ("job", "step", "head_ref"))
    if _workflow_evidence_route(body, job, step, head_ref):
        return []
    return [{
        "code": "scoped_workflow_unverified", "severity": "error", "path": workflow,
        "message": f"Candidate workflow lacks the declared static route for job {job}, step {step}.",
        "workflow_proof": {
            "version": 1, "workflow": workflow, "job": job, "step": step,
            "head_ref": head_ref, "candidate_sha": candidate_sha, "selection": selected,
        },
    }]


def _snapshot_path(root: Path, value: Path | None) -> Path:
    path = (
        (root / DEFAULT_SNAPSHOT)
        if value is None
        else (value if value.is_absolute() else root / value)
    )
    resolved = path.resolve()
    if value is None and not resolved.is_relative_to(root):
        raise WorkloadPreflightError(
            "snapshot_path", "canonical workload snapshot escapes the project"
        )
    return resolved


def _failure(
    path: Path,
    code: str,
    message: str,
    root: Path | None = None,
) -> dict[str, object]:
    display = (
        path.relative_to(root).as_posix()
        if root is not None and path.is_relative_to(root)
        else str(path)
    )
    return {
        "configured": True,
        "ok": False,
        "status": "blocked",
        "snapshot": display,
        "errors": [{"code": code, "message": message}],
        "provider_calls": 0,
        "network_calls": 0,
        "task_commands_run": 0,
    }


def _read_snapshot(path: Path) -> tuple[dict[str, object], str]:
    try:
        if path.stat().st_size > _MAX_SNAPSHOT_BYTES or path.is_symlink():
            raise WorkloadPreflightError(
                "snapshot_size", "workload snapshot is oversized or a symlink"
            )
        source = path.read_text(encoding="utf-8")
        raw: object = json.loads(source, object_pairs_hook=_distinct_fields)
    except WorkloadPreflightError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise WorkloadPreflightError(
            "snapshot_json", "workload snapshot is unreadable or malformed"
        ) from exc
    if not isinstance(raw, dict):
        raise WorkloadPreflightError("snapshot_schema", "workload snapshot root must be an object")
    canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return raw, hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _audit(
    root: Path,
    store: SourceStateStore,
    snapshot: dict[str, object],
    snapshot_digest: str,
) -> dict[str, object]:
    _fields(
        snapshot, {"schema_version", "base_revision", "expected", "changes", "children"}, "snapshot"
    )
    if snapshot.get("schema_version") != 1:
        raise WorkloadPreflightError(
            "snapshot_version", "workload snapshot schema_version must be 1"
        )
    base = _revision(snapshot.get("base_revision"), "base_revision")
    _verify_base(root, base)
    changes = _changes(snapshot.get("changes"))
    children = _children(snapshot.get("children"))
    expected = _expected(snapshot.get("expected"))
    by_id = {item.change_id: item for item in changes}
    _verify_dependencies(by_id)
    manifests = _manifests(root, base, changes)
    _verify_sources(store, changes, children)
    _verify_children(by_id, manifests, children)
    admissions, task_types = _classify(root, base, changes, manifests)
    _verify_shared_files(by_id, manifests)
    counts = _counts(changes, children, task_types)
    if counts != expected:
        raise WorkloadPreflightError(
            "count_mismatch",
            f"computed workload totals {counts} do not match expected {expected}",
        )
    return {
        "configured": True,
        "ok": True,
        "status": "ready",
        "schema_version": 1,
        "snapshot_digest": snapshot_digest,
        "base_revision": base,
        "counts": counts,
        "manifest_blobs": {key: manifests[key].blob_sha for key in sorted(manifests)},
        "admissions": admissions,
        "task_types": sorted(task_types),
        "errors": [],
        "provider_calls": 0,
        "network_calls": 0,
        "task_commands_run": 0,
    }


def _changes(value: object) -> tuple[ChangeRecord, ...]:
    if not isinstance(value, list) or not value or len(value) > _MAX_CHANGES:
        raise WorkloadPreflightError("changes", "changes must be a bounded non-empty list")
    changes = tuple(_change(item) for item in value)
    ids = [item.change_id for item in changes]
    tasks = [item.task_id for item in changes if item.task_id is not None]
    if len(set(ids)) != len(ids) or len(set(tasks)) != len(tasks):
        raise WorkloadPreflightError(
            "duplicate_change", "change and task identities must be distinct"
        )
    implementation_sources = [item.implementation.source_id for item in changes]
    specification_sources = [item.specification.source_id for item in changes]
    if (
        len(set(implementation_sources)) != len(implementation_sources)
        or len(set(specification_sources)) != len(specification_sources)
        or set(implementation_sources) & set(specification_sources)
    ):
        raise WorkloadPreflightError(
            "duplicate_source", "implementation and specification issue bindings must be distinct"
        )
    return changes


def _change(value: object) -> ChangeRecord:
    if not isinstance(value, dict):
        raise WorkloadPreflightError("change_schema", "change records must be objects")
    _fields(
        value,
        {
            "id",
            "kind",
            "task_id",
            "implementation_source",
            "specification_source",
            "spec_pin",
            "manifest_revision",
            "manifest_path",
            "authority",
            "hold_reason",
            "dependencies",
            "scenarios",
            "task_type",
            "capability",
        },
        "change",
    )
    change_id = _identifier(value.get("id"), "change id")
    kind = value.get("kind")
    if kind not in {"direct", "delegated", "planning-only"}:
        raise WorkloadPreflightError("change_kind", f"change {change_id} has an invalid kind")
    task_id = value.get("task_id")
    if task_id is not None:
        task_id = _identifier(task_id, f"task id for {change_id}")
    authority = value.get("authority")
    if authority not in AUTHORITY_STATES:
        raise WorkloadPreflightError("authority", f"change {change_id} has an invalid authority")
    hold = value.get("hold_reason")
    if authority == "PROJECT-HOLD":
        hold = _text(hold, f"hold reason for {change_id}")
    elif hold is not None:
        raise WorkloadPreflightError(
            "authority", f"change {change_id} has a hold reason without PROJECT-HOLD"
        )
    dependencies = _identifiers(value.get("dependencies"), f"dependencies for {change_id}")
    scenarios = value.get("scenarios")
    if type(scenarios) is not int or not 0 <= scenarios <= 10000:
        raise WorkloadPreflightError(
            "scenarios", f"change {change_id} has an invalid scenario count"
        )
    task_type = value.get("task_type")
    capability = value.get("capability")
    if task_type is not None and task_type not in TASK_TYPES:
        raise WorkloadPreflightError("task_type", f"change {change_id} has an invalid task type")
    if capability is not None and not isinstance(capability, dict):
        raise WorkloadPreflightError(
            "capability", f"change {change_id} capability must be an object"
        )
    _change_shape(str(kind), task_id, task_type, capability, change_id)
    return ChangeRecord(
        change_id=change_id,
        kind=str(kind),
        task_id=task_id,
        implementation=_source(value.get("implementation_source"), "implementation", change_id),
        specification=_source(value.get("specification_source"), "specification", change_id),
        spec_pin=_revision(value.get("spec_pin"), f"spec pin for {change_id}"),
        manifest_revision=_revision(
            value.get("manifest_revision"), f"manifest revision for {change_id}"
        ),
        manifest_path=_path(value.get("manifest_path"), f"manifest path for {change_id}"),
        authority=str(authority),
        hold_reason=hold if isinstance(hold, str) else None,
        dependencies=dependencies,
        scenarios=scenarios,
        task_type=task_type if isinstance(task_type, str) else None,
        capability=capability,
    )


def _change_shape(
    kind: str,
    task_id: str | None,
    task_type: object,
    capability: object,
    change_id: str,
) -> None:
    if kind == "direct" and task_id is None:
        raise WorkloadPreflightError("change_shape", f"direct change {change_id} lacks a task id")
    if kind != "direct" and (
        task_id is not None or task_type is not None or capability is not None
    ):
        raise WorkloadPreflightError(
            "change_shape", f"non-direct change {change_id} contains executable task data"
        )
    if (task_type is None) != (capability is None):
        raise WorkloadPreflightError(
            "change_shape", f"change {change_id} must bind task type and capability together"
        )


def _children(value: object) -> tuple[ChildRecord, ...]:
    if not isinstance(value, list) or len(value) > _MAX_CHILDREN:
        raise WorkloadPreflightError("children", "children must be a bounded list")
    children = tuple(_child(item) for item in value)
    ids = [item.change_id for item in children]
    if len(set(ids)) != len(ids):
        raise WorkloadPreflightError("duplicate_child", "child identities must be distinct")
    active_changes = [
        item.active_change_id for item in children if item.active_change_id is not None
    ]
    registered_sources = [
        item.implementation.source_id
        for item in children
        if item.state == "REGISTERED-PROJECT-HOLD" and item.implementation is not None
    ]
    if len(set(active_changes)) != len(active_changes):
        raise WorkloadPreflightError(
            "duplicate_child_activation", "active direct child mappings must be one-to-one"
        )
    if len(set(registered_sources)) != len(registered_sources):
        raise WorkloadPreflightError(
            "duplicate_child_source", "registered child source bindings must be distinct"
        )
    return children


def _child(value: object) -> ChildRecord:
    if not isinstance(value, dict):
        raise WorkloadPreflightError("child_schema", "child records must be objects")
    _fields(value, {"id", "parent", "state", "implementation_source", "active_change"}, "child")
    change_id = _identifier(value.get("id"), "child id")
    parent = _identifier(value.get("parent"), f"parent for {change_id}")
    state = value.get("state")
    if state not in CHILD_STATES:
        raise WorkloadPreflightError("child_state", f"child {change_id} has an invalid state")
    source_value = value.get("implementation_source")
    implementation = (
        None if source_value is None else _source(source_value, "child implementation", change_id)
    )
    active = value.get("active_change")
    if active is not None:
        active = _identifier(active, f"active change for {change_id}")
    if state == "ACTIVE-DIRECT" and (implementation is None or active is None):
        raise WorkloadPreflightError(
            "child_state", f"ACTIVE-DIRECT child {change_id} lacks source or active change"
        )
    if state == "REGISTERED-PROJECT-HOLD" and (implementation is None or active is not None):
        raise WorkloadPreflightError(
            "child_state", f"registered held child {change_id} has invalid activation data"
        )
    if state in {"DRAFT", "HISTORICAL"} and (implementation is not None or active is not None):
        raise WorkloadPreflightError(
            "child_state", f"non-materialized child {change_id} has executable data"
        )
    return ChildRecord(
        change_id, parent, str(state), implementation, active if isinstance(active, str) else None
    )


def _expected(value: object) -> dict[str, int]:
    names = {
        "active_changes",
        "direct",
        "delegated",
        "planning_only",
        "children",
        "scenarios",
        "active_direct_children",
        "registered_project_hold_children",
        "historical_children",
        "draft_children",
        "task_types",
    }
    if not isinstance(value, dict) or set(value) != names:
        raise WorkloadPreflightError("expected", "expected totals have an invalid schema")
    if not all(type(item) is int and item >= 0 for item in value.values()):
        raise WorkloadPreflightError("expected", "expected totals must be non-negative integers")
    return {key: int(value[key]) for key in sorted(value)}


def _manifests(
    root: Path,
    base: str,
    changes: tuple[ChangeRecord, ...],
) -> dict[str, ScopeManifest]:
    manifests: dict[str, ScopeManifest] = {}
    git = GitWorkspace(root)
    for change in changes:
        try:
            pin_result = git.run(
                "--no-replace-objects",
                "merge-base",
                "--is-ancestor",
                change.spec_pin,
                base,
                check=False,
            )
        except GitError as exc:
            raise WorkloadPreflightError(
                "spec_pin", f"change {change.change_id} specification pin cannot be resolved"
            ) from exc
        if pin_result.returncode != 0:
            raise WorkloadPreflightError(
                "spec_pin",
                f"change {change.change_id} specification pin is not an ancestor of the base",
            )
        try:
            manifest = read_scope_manifest(
                root,
                change.manifest_revision,
                base,
                change.manifest_path,
            )
        except ScopeManifestError as exc:
            raise WorkloadPreflightError("manifest", f"change {change.change_id}: {exc}") from exc
        if manifest.kind != change.kind:
            raise WorkloadPreflightError(
                "manifest_kind", f"change {change.change_id} kind disagrees with its manifest"
            )
        if change.manifest_path in {path for path, _operation in manifest.files}:
            raise WorkloadPreflightError(
                "manifest_self_scope",
                f"change {change.change_id} grants its own authority manifest as writable scope",
            )
        manifests[change.change_id] = manifest
    return manifests


def _verify_sources(
    store: SourceStateStore,
    changes: tuple[ChangeRecord, ...],
    children: tuple[ChildRecord, ...],
) -> None:
    active_sources = {
        binding.source_id
        for change in changes
        for binding in (change.implementation, change.specification)
    }
    for change in changes:
        implementation = _source_state(store, change.implementation, change.change_id)
        specification = _source_state(store, change.specification, change.change_id)
        _reciprocal(change, implementation, specification)
        _source_authority(change, implementation)
    for child in children:
        if child.implementation is not None:
            if (
                child.state == "REGISTERED-PROJECT-HOLD"
                and child.implementation.source_id in active_sources
            ):
                raise WorkloadPreflightError(
                    "duplicate_child_source",
                    f"registered child {child.change_id} reuses an active source binding",
                )
            state = _source_state(store, child.implementation, child.change_id)
            if (
                child.state == "REGISTERED-PROJECT-HOLD"
                and state.get("workload_authority") != "PROJECT-HOLD"
            ):
                raise WorkloadPreflightError(
                    "child_source_authority",
                    f"registered child {child.change_id} is not held in the source cache",
                )


def _source_state(
    store: SourceStateStore,
    binding: SourceBinding,
    owner: str,
) -> dict[str, object]:
    state = store.source_state("github", binding.source_id)
    if not state or "admission_pending" in state or "source_unavailable" in state:
        raise WorkloadPreflightError(
            "source_incomplete", f"source #{binding.source_id} for {owner} is missing or incomplete"
        )
    if state.get("revision") != binding.revision:
        raise WorkloadPreflightError(
            "source_revision", f"source #{binding.source_id} for {owner} changed revision"
        )
    if source_body_digest(str(state.get("objective", ""))) != binding.body_digest:
        raise WorkloadPreflightError(
            "source_body", f"source #{binding.source_id} for {owner} changed body"
        )
    if source_authority_digest(state) != binding.digest:
        raise WorkloadPreflightError(
            "source_stale", f"source #{binding.source_id} for {owner} differs from the snapshot"
        )
    return state


def _reciprocal(
    change: ChangeRecord,
    implementation: Mapping[str, object],
    specification: Mapping[str, object],
) -> None:
    implementation_body = str(implementation.get("objective", ""))
    specification_body = str(specification.get("objective", ""))
    governing = re.findall(
        r"^\s*governing\s+specification\s+issue\s*:\s*#(\d+)\b",
        implementation_body,
        re.IGNORECASE | re.MULTILINE,
    )
    implementations = re.findall(
        r"^\s*specification\s+for\s+implementation\s*:\s*#(\d+)\b",
        specification_body,
        re.IGNORECASE | re.MULTILINE,
    )
    pin = re.findall(
        r"^\s*approved\s+specification\s+commit\s*:\s*`?([0-9a-f]{40}(?:[0-9a-f]{24})?)\b`?",
        implementation_body,
        re.IGNORECASE | re.MULTILINE,
    )
    specification_pin = re.findall(
        r"^\s*approved\s+(?:specification\s+commit|exact\s+revision)\s*:\s*`?"
        r"([0-9a-f]{40}(?:[0-9a-f]{24})?)\b`?",
        specification_body,
        re.IGNORECASE | re.MULTILINE,
    )
    if governing != [change.specification.source_id] or implementations != [
        change.implementation.source_id
    ]:
        raise WorkloadPreflightError(
            "source_binding", f"change {change.change_id} source issues are not reciprocal"
        )
    if [item.casefold() for item in pin] != [change.spec_pin]:
        raise WorkloadPreflightError(
            "source_pin",
            f"change {change.change_id} implementation source has another approved pin",
        )
    if [item.casefold() for item in specification_pin] != [change.spec_pin]:
        raise WorkloadPreflightError(
            "source_pin",
            f"change {change.change_id} specification source has another approved pin",
        )


def _source_authority(change: ChangeRecord, implementation: Mapping[str, object]) -> None:
    state = str(implementation.get("state", "")).upper()
    eligible = implementation.get("eligible") is True
    if implementation.get("workload_authority") != change.authority:
        raise WorkloadPreflightError(
            "source_authority",
            f"change {change.change_id} authority disagrees with the source cache",
        )
    source_hold = implementation.get("hold_reason")
    if change.authority == "PROJECT-HOLD" and source_hold != change.hold_reason:
        raise WorkloadPreflightError(
            "source_authority",
            f"change {change.change_id} hold reason disagrees with the source cache",
        )
    if change.authority != "PROJECT-HOLD" and source_hold is not None:
        raise WorkloadPreflightError(
            "source_authority",
            f"change {change.change_id} has a source hold without held authority",
        )
    if change.authority == "READY" and (state != "OPEN" or not eligible):
        raise WorkloadPreflightError(
            "source_authority",
            f"READY change {change.change_id} is not open and eligible in source cache",
        )
    if change.authority in {"ACCEPTED", "HISTORICAL"} and state != "CLOSED":
        raise WorkloadPreflightError(
            "source_authority", f"completed change {change.change_id} is not closed in source cache"
        )


def _verify_dependencies(by_id: Mapping[str, ChangeRecord]) -> None:
    for change in by_id.values():
        missing = sorted(set(change.dependencies) - set(by_id))
        if missing or change.change_id in change.dependencies:
            raise WorkloadPreflightError(
                "dependency", f"change {change.change_id} has an unknown or self dependency"
            )
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(change_id: str) -> None:
        if change_id in visiting:
            raise WorkloadPreflightError(
                "dependency_cycle", f"dependency cycle reaches {change_id}"
            )
        if change_id in visited:
            return
        visiting.add(change_id)
        for dependency in by_id[change_id].dependencies:
            visit(dependency)
        visiting.remove(change_id)
        visited.add(change_id)

    for change_id in sorted(by_id):
        visit(change_id)


def _verify_children(
    by_id: Mapping[str, ChangeRecord],
    manifests: Mapping[str, ScopeManifest],
    children: tuple[ChildRecord, ...],
) -> None:
    by_parent: dict[str, list[ChildRecord]] = {}
    for child in children:
        parent = by_id.get(child.parent_id)
        if parent is None or parent.kind != "delegated":
            raise WorkloadPreflightError(
                "child_parent", f"child {child.change_id} lacks one delegated parent"
            )
        by_parent.setdefault(child.parent_id, []).append(child)
        if child.state == "ACTIVE-DIRECT":
            active = by_id.get(str(child.active_change_id))
            if (
                active is None
                or active.kind != "direct"
                or active.authority not in {"READY", "ACCEPTED"}
                or active.implementation != child.implementation
            ):
                raise WorkloadPreflightError(
                    "child_activation", f"child {child.change_id} lacks its direct active record"
                )
    for change in by_id.values():
        if change.kind != "delegated":
            continue
        declared = set(manifests[change.change_id].children)
        recorded = {child.change_id for child in by_parent.get(change.change_id, [])}
        if declared != recorded:
            raise WorkloadPreflightError(
                "child_inventory",
                f"delegated parent {change.change_id} child inventory differs from its manifest",
            )


def _classify(
    root: Path,
    base: str,
    changes: tuple[ChangeRecord, ...],
    manifests: Mapping[str, ScopeManifest],
) -> tuple[dict[str, dict[str, object]], set[str]]:
    by_id = {item.change_id: item for item in changes}
    admissions: dict[str, dict[str, object]] = {}
    task_types: set[str] = set()
    for change in changes:
        if change.authority == "READY":
            if (
                change.kind != "direct"
                or change.task_id is None
                or change.task_type not in TASK_TYPES
            ):
                raise WorkloadPreflightError(
                    "ready_shape",
                    f"READY change {change.change_id} is not an executable direct task",
                )
            if change.capability is None:
                raise WorkloadPreflightError(
                    "capability", f"READY change {change.change_id} lacks capability data"
                )
            incomplete = [
                item for item in change.dependencies if by_id[item].authority != "ACCEPTED"
            ]
            if incomplete:
                raise WorkloadPreflightError(
                    "dependency_hold",
                    f"READY change {change.change_id} has unaccepted dependencies",
                )
            contract = _contract(root, change.task_id)
            problem = contract_admission_problem(contract)
            if problem:
                raise WorkloadPreflightError(
                    "contract_admission",
                    f"task {change.task_id} contract is not admissible: {problem}",
                )
            manifest = manifests[change.change_id]
            expected_files = tuple(path for path, _ in manifest.files)
            if _contract_write_scope(contract) != expected_files:
                raise WorkloadPreflightError(
                    "scope_mismatch",
                    f"task {change.task_id} contract differs from {change.change_id} manifest",
                )
            _capability(root, base, change, manifest, contract)
            admissions[change.task_id] = {
                "change_id": change.change_id,
                "status": "READY",
                "reason": "computed authority, dependencies, scope and capability pass",
                "files": list(expected_files),
                "operations": [
                    {"path": path, "operation": operation} for path, operation in manifest.files
                ],
                "task_type": change.task_type,
            }
            task_types.add(change.task_type)
        elif change.task_id is not None:
            admissions[change.task_id] = {
                "change_id": change.change_id,
                "status": change.authority,
                "reason": change.hold_reason
                or f"{change.authority.lower()} changes are not executable",
                "files": [path for path, _ in manifests[change.change_id].files],
                "task_type": change.task_type,
            }
    return dict(sorted(admissions.items())), task_types


def _contract(root: Path, task_id: str) -> ChangeContract:
    path = task_contract_path(root, task_id)
    if path is None:
        raise WorkloadPreflightError(
            "contract_missing", f"READY task {task_id} has no explicit contract"
        )
    try:
        return parse_contract(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, ContractError) as exc:
        raise WorkloadPreflightError(
            "contract_invalid", f"READY task {task_id} contract is invalid"
        ) from exc


def _contract_write_scope(contract: ChangeContract) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                *contract.allowed_files,
                *contract.allowed_generated_files,
                *contract.approved_scope_expansions,
            }
        )
    )


def _capability(
    root: Path,
    base: str,
    change: ChangeRecord,
    manifest: ScopeManifest,
    contract: ChangeContract,
) -> None:
    capability = dict(change.capability or {})
    gate = capability.pop("aggregate_gate", None)
    if not isinstance(gate, str) or gate not in {item.name for item in contract.gates}:
        raise WorkloadPreflightError(
            "aggregate_gate", f"change {change.change_id} lost its aggregate contract gate"
        )
    validator = _CAPABILITY_VALIDATORS[str(change.task_type)]
    validator(root, base, change, manifest, capability)


def _validate_typescript(
    root: Path,
    base: str,
    change: ChangeRecord,
    manifest: ScopeManifest,
    capability: dict[str, object],
) -> None:
    _fields(capability, {"focused_test", "command"}, "typescript-node capability")
    target = _path(capability.get("focused_test"), "TypeScript focused test")
    command = _command(
        root,
        base,
        manifest,
        capability.get("command"),
        change.change_id,
        ("--test",),
        "typescript_command",
    )
    if command[0:2] != ("node", "--test") or target not in command:
        raise WorkloadPreflightError(
            "typescript_command", f"change {change.change_id} lacks exact node --test coverage"
        )
    _authorized_path(root, base, manifest, target)


def _validate_python(
    root: Path,
    base: str,
    change: ChangeRecord,
    manifest: ScopeManifest,
    capability: dict[str, object],
) -> None:
    _fields(capability, {"focused_test", "project_marker", "command"}, "python-api capability")
    target = _path(capability.get("focused_test"), "Python focused test")
    marker = _path(capability.get("project_marker"), "Python project marker")
    command = _command(
        root,
        base,
        manifest,
        capability.get("command"),
        change.change_id,
        ("-m", "pytest"),
        "python_command",
    )
    if (
        command[0].find("/") < 0
        or command[1:3] != ("-m", "pytest")
        or target not in command
        or not _base_executable_exists(root, base, command[0])
    ):
        raise WorkloadPreflightError(
            "python_command", f"change {change.change_id} lacks exact pytest coverage"
        )
    _authorized_path(root, base, manifest, target)
    _base_file(root, base, marker, "python_marker")


def _validate_ui(
    root: Path,
    base: str,
    change: ChangeRecord,
    manifest: ScopeManifest,
    capability: dict[str, object],
) -> None:
    _fields(
        capability,
        {
            "routes",
            "route_files",
            "viewports",
            "hash_manifest",
            "loopback_only",
            "exact_candidate",
            "independent_decision",
        },
        "ui-browser capability",
    )
    routes, route_files, viewports = (
        capability.get("routes"),
        capability.get("route_files"),
        capability.get("viewports"),
    )
    if (
        not isinstance(routes, list)
        or not routes
        or not all(isinstance(item, str) and item.startswith("/") for item in routes)
        or len(set(routes)) != len(routes)
        or not isinstance(route_files, dict)
        or set(route_files) != set(routes)
        or not all(isinstance(item, str) and literal_path(item) for item in route_files.values())
        or not isinstance(viewports, list)
        or not viewports
        or not all(
            isinstance(item, list)
            and len(item) == 2
            and all(type(size) is int and size > 0 for size in item)
            for item in viewports
        )
        or capability.get("loopback_only") is not True
        or capability.get("exact_candidate") is not True
        or capability.get("independent_decision") is not True
    ):
        raise WorkloadPreflightError(
            "ui_evidence", f"change {change.change_id} has an unsafe browser evidence route"
        )
    target = _path(capability.get("hash_manifest"), "browser hash manifest")
    _authorized_path(root, base, manifest, target)
    for route, route_file in route_files.items():
        if not isinstance(route, str) or not isinstance(route_file, str):
            raise WorkloadPreflightError(
                "ui_evidence", f"change {change.change_id} has malformed route evidence"
            )
        _authorized_path(root, base, manifest, route_file)


def _validate_workflow(
    root: Path,
    base: str,
    change: ChangeRecord,
    manifest: ScopeManifest,
    capability: dict[str, object],
) -> None:
    _fields(
        capability, {"workflow", "job", "step", "head_ref", "authorized"}, "workflow capability"
    )
    workflow = _path(capability.get("workflow"), "workflow path")
    job = _text(capability.get("job"), "workflow job")
    step = _text(capability.get("step"), "workflow step")
    if (
        capability.get("authorized") is not True
        or capability.get("head_ref") != "${{ github.event.pull_request.head.sha }}"
    ):
        raise WorkloadPreflightError(
            "workflow_authority",
            f"change {change.change_id} workflow route is not exact-head authorized",
        )
    _authorized_path(root, base, manifest, workflow)
    body = _base_text(root, base, workflow, "workflow_missing")
    if not _workflow_evidence_route(body, job, step, str(capability["head_ref"])):
        raise WorkloadPreflightError(
            "workflow_evidence",
            f"change {change.change_id} workflow evidence route is absent or skippable",
        )


def _workflow_evidence_route(body: str, job: str, step: str, head_ref: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", job) or "continue-on-error: true" in body:
        return False
    lines = body.splitlines()
    job_index = next(
        (
            index
            for index, line in enumerate(lines)
            if re.fullmatch(rf"  {re.escape(job)}:\s*", line)
        ),
        None,
    )
    if job_index is None or not any(line.rstrip() == "jobs:" for line in lines[:job_index]):
        return False
    job_lines: list[str] = []
    for line in lines[job_index + 1 :]:
        if line and not line.startswith("    "):
            break
        job_lines.append(line)
    # This bounded verifier cannot prove arbitrary conditions or tolerated failures.
    # Reject them in the selected job rather than treating a disabled route as proof.
    if any(re.match(r"\s*(?:-\s*)?[\"']?(?:if|continue-on-error)[\"']?\s*:", line)
           for line in job_lines):
        return False
    for index, line in enumerate(job_lines):
        if re.fullmatch(rf"\s+-\s+name:\s*{re.escape(step)}\s*", line):
            step_lines = job_lines[index + 1 :]
            next_step = next(
                (offset for offset, item in enumerate(step_lines) if re.match(r"\s+-\s+", item)),
                len(step_lines),
            )
            return any(
                re.match(r"\s+run:\s*", item) and head_ref in item
                for item in step_lines[:next_step]
            )
    return False


def _validate_multi_package(
    root: Path,
    base: str,
    change: ChangeRecord,
    manifest: ScopeManifest,
    capability: dict[str, object],
) -> None:
    _fields(capability, {"packages", "commands", "dependency_order"}, "multi-package capability")
    packages, commands, order = (
        capability.get("packages"),
        capability.get("commands"),
        capability.get("dependency_order"),
    )
    if (
        not isinstance(packages, list)
        or len(packages) < 2
        or not all(isinstance(item, str) and literal_path(item) for item in packages)
        or len(set(packages)) != len(packages)
        or not isinstance(commands, list)
        or len(commands) < len(packages)
        or not isinstance(order, list)
        or set(order) != set(packages)
        or len(order) != len(packages)
    ):
        raise WorkloadPreflightError(
            "multi_package", f"change {change.change_id} lacks bounded package coverage and order"
        )
    package_names: dict[str, str] = {}
    package_payloads: dict[str, dict[str, object]] = {}
    for package in packages:
        package_path = str(package)
        try:
            payload = json.loads(_base_text(root, base, package_path, "package_missing"))
        except (TypeError, ValueError) as exc:
            raise WorkloadPreflightError(
                "multi_package", f"change {change.change_id} package metadata is malformed"
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("name"), str):
            raise WorkloadPreflightError(
                "multi_package", f"change {change.change_id} package metadata lacks a name"
            )
        name = str(payload["name"])
        if name in package_names:
            raise WorkloadPreflightError(
                "multi_package", f"change {change.change_id} package names are not distinct"
            )
        package_names[name] = package_path
        package_payloads[package_path] = payload
    positions = {str(package): index for index, package in enumerate(order)}
    for package_path, payload in package_payloads.items():
        dependencies = payload.get("dependencies", {})
        if not isinstance(dependencies, dict):
            raise WorkloadPreflightError(
                "multi_package", f"change {change.change_id} package dependencies are malformed"
            )
        for dependency in set(dependencies) & set(package_names):
            if positions[package_names[dependency]] >= positions[package_path]:
                raise WorkloadPreflightError(
                    "multi_package",
                    f"change {change.change_id} package dependency order disagrees with the base tree",
                )
    command_argv = [
        _command(root, base, manifest, command, change.change_id) for command in commands
    ]
    if any(not any(package in argv for argv in command_argv) for package in packages):
        raise WorkloadPreflightError(
            "multi_package", f"change {change.change_id} lacks a command for every named package"
        )


def _validate_data_migration(
    root: Path,
    base: str,
    change: ChangeRecord,
    manifest: ScopeManifest,
    capability: dict[str, object],
) -> None:
    _fields(
        capability, {"profile", "local_only", "disposable", "commands"}, "data-migration capability"
    )
    profile = _path(capability.get("profile"), "migration profile")
    commands = capability.get("commands")
    if (
        capability.get("local_only") is not True
        or capability.get("disposable") is not True
        or not isinstance(commands, dict)
    ):
        raise WorkloadPreflightError(
            "migration_profile",
            f"change {change.change_id} lacks a disposable local migration profile",
        )
    if dict(manifest.files).get(profile) != "modify":
        raise WorkloadPreflightError(
            "migration_profile",
            f"change {change.change_id} migration profile is not derived from the base tree",
        )
    try:
        profile_data = json.loads(_base_text(root, base, profile, "migration_profile"))
    except (TypeError, ValueError) as exc:
        raise WorkloadPreflightError(
            "migration_profile", f"change {change.change_id} migration profile is malformed"
        ) from exc
    endpoint = profile_data.get("endpoint") if isinstance(profile_data, dict) else None
    try:
        parsed = urlsplit(endpoint) if isinstance(endpoint, str) else None
        hostname = parsed.hostname if parsed is not None else None
    except ValueError as exc:
        raise WorkloadPreflightError(
            "migration_profile", f"change {change.change_id} migration endpoint is malformed"
        ) from exc
    if (
        not isinstance(profile_data, dict)
        or set(profile_data) != {"endpoint", "disposable", "destructive_scope"}
        or profile_data.get("disposable") is not True
        or profile_data.get("destructive_scope") != "transaction"
        or parsed is None
        or parsed.scheme not in {"postgres", "postgresql"}
        or hostname not in {"127.0.0.1", "localhost", "::1"}
    ):
        raise WorkloadPreflightError(
            "migration_profile",
            f"change {change.change_id} migration profile is not bounded and loopback-only",
        )
    if set(commands) != {"transaction", "migration", "rollback", "restart"}:
        raise WorkloadPreflightError(
            "migration_commands",
            f"change {change.change_id} lacks transaction/migration/rollback/restart checks",
        )
    dangerous = {"--drop-all", "--force", "--production", "--no-transaction"}
    for command in commands.values():
        argv = _command(root, base, manifest, command, change.change_id)
        if dangerous & set(argv) or any("://" in argument for argument in argv):
            raise WorkloadPreflightError(
                "migration_commands",
                f"change {change.change_id} migration command contains an unbounded endpoint or operation",
            )


def _validate_recovery(
    root: Path,
    base: str,
    change: ChangeRecord,
    manifest: ScopeManifest,
    capability: dict[str, object],
) -> None:
    _fields(
        capability,
        {"checkpoints", "preserve_identities", "uncertain_process", "command"},
        "recovery capability",
    )
    checkpoints, identities = capability.get("checkpoints"), capability.get("preserve_identities")
    if (
        not isinstance(checkpoints, dict)
        or set(checkpoints) != {"planning", "implementation", "validation"}
        or not all(isinstance(item, str) and literal_path(item) for item in checkpoints.values())
        or len({str(item) for item in checkpoints.values()}) != 3
        or not isinstance(identities, dict)
        or identities
        != {
            "spec": change.spec_pin,
            "base": base,
            "candidate": "UNBOUND",
            "process": "NONE",
        }
        or capability.get("uncertain_process") != "block"
    ):
        raise WorkloadPreflightError(
            "recovery_identity", f"change {change.change_id} lacks required recovery identities"
        )
    for path in checkpoints.values():
        _authorized_path(root, base, manifest, _path(path, "recovery checkpoint"))
    _command(root, base, manifest, capability.get("command"), change.change_id)


_CAPABILITY_VALIDATORS = {
    "typescript-node": _validate_typescript,
    "python-api": _validate_python,
    "ui-browser": _validate_ui,
    "workflow": _validate_workflow,
    "multi-package": _validate_multi_package,
    "data-migration": _validate_data_migration,
    "recovery": _validate_recovery,
}


def _command(
    root: Path,
    base: str,
    manifest: ScopeManifest,
    value: object,
    owner: str,
    fixed_non_file_args: tuple[str, ...] = (),
    argument_code: str = "command_argument",
) -> tuple[str, ...]:
    if not isinstance(value, dict):
        raise WorkloadPreflightError("command", f"change {owner} command must be an object")
    _fields(value, {"argv", "cwd", "timeout_seconds", "targets"}, "command")
    argv, cwd, timeout, targets = (
        value.get("argv"),
        value.get("cwd"),
        value.get("timeout_seconds"),
        value.get("targets"),
    )
    if (
        not isinstance(argv, list)
        or not 1 <= len(argv) <= 32
        or not all(
            isinstance(item, str) and item and item == item.strip() and len(item) <= 1024
            for item in argv
        )
        or not isinstance(cwd, str)
        or (cwd != "." and not literal_path(cwd))
        or type(timeout) is not int
        or not 1 <= timeout <= 86_400
        or not isinstance(targets, list)
        or not targets
    ):
        raise WorkloadPreflightError("command", f"change {owner} command is malformed")
    executable = str(argv[0])
    if ("/" in executable and not _base_executable_exists(root, base, executable)) or (
        "/" not in executable and shutil.which(executable) is None
    ):
        raise WorkloadPreflightError(
            "command_executable", f"change {owner} command executable is unavailable: {executable}"
        )
    normalized_targets = tuple(_path(item, "command target") for item in targets)
    if len(set(normalized_targets)) != len(normalized_targets):
        raise WorkloadPreflightError(
            "command_target", f"change {owner} command targets contain duplicates"
        )
    if set(normalized_targets) & set(fixed_non_file_args):
        raise WorkloadPreflightError(
            argument_code, f"change {owner} command argument declarations overlap"
        )
    for target in normalized_targets:
        _authorized_path(root, base, manifest, target)
        if target not in argv:
            raise WorkloadPreflightError(
                "command_target", f"change {owner} command does not name target {target}"
            )
    command_args = tuple(str(argument) for argument in argv[1:])
    if len(set(command_args)) != len(command_args):
        raise WorkloadPreflightError(
            argument_code, f"change {owner} command contains repeated arguments"
        )
    target_set = set(normalized_targets)
    if tuple(argument for argument in command_args if argument in target_set) != normalized_targets:
        raise WorkloadPreflightError(
            "command_target", f"change {owner} command target order or multiplicity differs"
        )
    non_file_args = tuple(argument for argument in command_args if argument not in target_set)
    if non_file_args != fixed_non_file_args:
        raise WorkloadPreflightError(
            argument_code, f"change {owner} command has undeclared non-file arguments"
        )
    if cwd != "." and not _base_tree_exists(root, base, cwd):
        raise WorkloadPreflightError(
            "command_cwd", f"change {owner} command cwd is absent from the base"
        )
    return tuple(str(item) for item in argv)


def _verify_shared_files(
    by_id: Mapping[str, ChangeRecord],
    manifests: Mapping[str, ScopeManifest],
) -> None:
    writers: dict[str, list[str]] = {}
    for change_id, manifest in manifests.items():
        change = by_id[change_id]
        if change.kind == "direct" and change.authority in {"READY", "ACCEPTED"}:
            for path, _operation in manifest.files:
                writers.setdefault(path.casefold(), []).append(change_id)
    for owners in writers.values():
        if len(owners) < 2:
            continue
        for left in owners:
            for right in owners:
                if left < right and not (
                    _depends_on(by_id, left, right) or _depends_on(by_id, right, left)
                ):
                    raise WorkloadPreflightError(
                        "shared_file_order",
                        f"shared-file writers {left} and {right} lack dependency order",
                    )


def _depends_on(by_id: Mapping[str, ChangeRecord], change_id: str, wanted: str) -> bool:
    pending = list(by_id[change_id].dependencies)
    seen: set[str] = set()
    while pending:
        item = pending.pop()
        if item == wanted:
            return True
        if item not in seen:
            seen.add(item)
            pending.extend(by_id[item].dependencies)
    return False


def _counts(
    changes: tuple[ChangeRecord, ...],
    children: tuple[ChildRecord, ...],
    task_types: set[str],
) -> dict[str, int]:
    return {
        "active_changes": len(changes),
        "active_direct_children": sum(item.state == "ACTIVE-DIRECT" for item in children),
        "children": len(children),
        "delegated": sum(item.kind == "delegated" for item in changes),
        "direct": sum(item.kind == "direct" for item in changes),
        "draft_children": sum(item.state == "DRAFT" for item in children),
        "historical_children": sum(item.state == "HISTORICAL" for item in children),
        "planning_only": sum(item.kind == "planning-only" for item in changes),
        "registered_project_hold_children": sum(
            item.state == "REGISTERED-PROJECT-HOLD" for item in children
        ),
        "scenarios": sum(item.scenarios for item in changes),
        "task_types": len(task_types),
    }


def _verify_base(root: Path, base: str) -> None:
    git = GitWorkspace(root)
    try:
        head = git.head()
        resolved = git.run(
            "--no-replace-objects", "rev-parse", "--verify", f"{base}^{{commit}}"
        ).stdout.strip()
    except GitError as exc:
        raise WorkloadPreflightError("base_revision", "workload base cannot be resolved") from exc
    if resolved != base or head != base:
        raise WorkloadPreflightError(
            "base_revision", "workload base must equal the exact project HEAD"
        )


def _authorized_path(root: Path, base: str, manifest: ScopeManifest, path: str) -> None:
    operations = dict(manifest.files)
    if path in operations:
        return
    _base_file(root, base, path, "capability_path")


def _base_file(root: Path, base: str, path: str, code: str) -> None:
    if not _base_file_exists(root, base, path):
        raise WorkloadPreflightError(code, f"required base file is missing: {path}")


def _base_file_exists(root: Path, base: str, path: str) -> bool:
    if not literal_path(path):
        return False
    result = GitWorkspace(root).run(
        "--no-replace-objects",
        "--literal-pathspecs",
        "ls-tree",
        base,
        "--",
        path,
        check=False,
        encoding="utf-8",
    )
    return (
        result.returncode == 0
        and bool(result.stdout.strip().split())
        and result.stdout.split()[0] in {"100644", "100755"}
    )


def _base_executable_exists(root: Path, base: str, path: str) -> bool:
    if not literal_path(path):
        return False
    result = GitWorkspace(root).run(
        "--no-replace-objects",
        "--literal-pathspecs",
        "ls-tree",
        base,
        "--",
        path,
        check=False,
        encoding="utf-8",
    )
    return (
        result.returncode == 0
        and bool(result.stdout.strip().split())
        and result.stdout.split()[0] == "100755"
    )


def _base_tree_exists(root: Path, base: str, path: str) -> bool:
    result = GitWorkspace(root).run(
        "--no-replace-objects",
        "--literal-pathspecs",
        "ls-tree",
        "-d",
        base,
        "--",
        path,
        check=False,
        encoding="utf-8",
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def _base_text(root: Path, base: str, path: str, code: str) -> str:
    _base_file(root, base, path, code)
    try:
        return str(
            GitWorkspace(root)
            .run("--no-replace-objects", "show", f"{base}:{path}", encoding="utf-8")
            .stdout
        )
    except (GitError, UnicodeDecodeError) as exc:
        raise WorkloadPreflightError(code, f"cannot read required base file: {path}") from exc


def _source(value: object, kind: str, owner: str) -> SourceBinding:
    if not isinstance(value, dict) or set(value) != {"id", "revision", "body_digest", "digest"}:
        raise WorkloadPreflightError(
            "source_binding", f"{kind} source for {owner} has an invalid schema"
        )
    source_id = _identifier(value.get("id"), f"{kind} source id for {owner}")
    revision = _text(value.get("revision"), f"{kind} source revision for {owner}")
    body_digest, digest = value.get("body_digest"), value.get("digest")
    if (
        not isinstance(body_digest, str)
        or not _DIGEST.fullmatch(body_digest)
        or not isinstance(digest, str)
        or not _DIGEST.fullmatch(digest)
    ):
        raise WorkloadPreflightError(
            "source_binding", f"{kind} source digest for {owner} is invalid"
        )
    return SourceBinding(source_id, revision, body_digest, digest)


def _fields(value: Mapping[str, object], expected: set[str], owner: str) -> None:
    if set(value) != expected:
        raise WorkloadPreflightError("schema", f"{owner} fields differ from the strict schema")


def _identifier(value: object, owner: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise WorkloadPreflightError("identifier", f"{owner} is invalid")
    return value


def _identifiers(value: object, owner: str) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > _MAX_CHANGES:
        raise WorkloadPreflightError("identifier_list", f"{owner} must be a bounded list")
    result = tuple(_identifier(item, owner) for item in value)
    if len(set(result)) != len(result):
        raise WorkloadPreflightError("identifier_list", f"{owner} contains duplicates")
    return result


def _revision(value: object, owner: str) -> str:
    if not isinstance(value, str) or not _REVISION.fullmatch(value):
        raise WorkloadPreflightError("revision", f"{owner} must be a full lowercase Git object id")
    return value


def _path(value: object, owner: str) -> str:
    if not literal_path(value):
        raise WorkloadPreflightError("path", f"{owner} must be a bounded literal project path")
    assert isinstance(value, str)
    return value


def _text(value: object, owner: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or len(value) > 1000
    ):
        raise WorkloadPreflightError("text", f"{owner} must be bounded non-empty text")
    return value


def _distinct_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return result
