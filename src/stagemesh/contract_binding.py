from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

from .auto_plan import source_file_scope_problem
from .capabilities import (
    CapabilityRegistryError,
    capability_policy_snapshot,
)
from .contract_feasibility import check_contract_feasibility
from .contracts import (
    CONTRACT_VERSION,
    BoundChangeContract,
    ChangeContract,
    ContractError,
    bind_contract,
    bound_contract_from_record,
    canonical_contract_json,
    contract_admission_problem,
    contract_scope_manifest,
    parse_contract,
    task_contract_path,
)
from .git import GitError, GitWorkspace
from .persistence import Store


class ContractRejected(ContractError):
    """Raised when a task may not start implementation; `reason` is the persisted failure code."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def bind_task_contract(
    store: Store, project: Path, task_id: str, baseline_sha: str
) -> BoundChangeContract:
    """Load, validate, canonicalize and freeze the task contract before the provider runs."""
    from .workload_preflight import (
        frozen_workload_selection_problem,
        preflight_workload,
        task_admission_problem,
    )

    workload_report = preflight_workload(project, store)
    workload_problem = task_admission_problem(
        project, store, task_id, report=workload_report
    )
    if workload_problem:
        raise ContractRejected("workload_preflight", workload_problem)
    selection_problem = frozen_workload_selection_problem(
        project, store, task_id, workload_report
    )
    if selection_problem:
        raise ContractRejected("workload_preflight", selection_problem)
    existing = store.task_contract(task_id)
    if existing is not None:
        try:
            bound = bound_contract_from_record(dict(existing))
        except ContractError as exc:
            raise ContractRejected("invalid_contract", str(exc)) from exc
        problem = contract_admission_problem(bound.contract)
        if problem:
            raise ContractRejected(
                "invalid_contract"
                if problem.startswith("invalid invariant:")
                else "placeholder_validation_gates",
                problem,
            )
        _require_audited_manifest(store, project, task_id, bound, baseline_sha)
        _require_source_scope(store, project, task_id, bound.contract)
        if store.latest_candidate(task_id) is None:
            _require_feasible(project, task_id, bound.contract)
        return bound
    path = task_contract_path(project, task_id)
    if path is None:
        raise ContractRejected(
            "missing_explicit_contract", f"no task-specific contract exists for {task_id}"
        )
    try:
        contract = parse_contract(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise ContractRejected("invalid_contract", f"change contract is invalid: {exc}") from exc
    if not contract.explicit:
        raise ContractRejected("missing_explicit_contract", "change contract must be explicit")
    if contract.scope_manifest_ref is not None:
        raise ContractRejected("manifest_rebind_required", "bind manifest authority through rebind-contract --from-manifest")
    problem = contract_admission_problem(contract)
    if problem:
        raise ContractRejected(
            "invalid_contract"
            if problem.startswith("invalid invariant:")
            else "placeholder_validation_gates",
            problem,
        )
    _require_source_scope(store, project, task_id, contract)
    _require_feasible(project, task_id, contract)
    try:
        capability_policy = capability_policy_snapshot(project, contract.capability_refs)
    except CapabilityRegistryError as exc:
        raise ContractRejected("capability_policy_unavailable", str(exc)) from exc
    canonical_json = canonical_contract_json(contract)
    digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    store.bind_task_contract(
        task_id,
        baseline_sha,
        CONTRACT_VERSION,
        digest,
        canonical_json,
        capability_digest=str(capability_policy["digest"]),
        capability_json=str(capability_policy["canonical_json"]),
    )
    return bound_contract_from_record(dict(store.task_contract(task_id)))


def _require_source_scope(
    store: Store, project: Path, task_id: str, contract: ChangeContract
) -> None:
    from .workload_preflight import task_admission_problem

    workload_problem = task_admission_problem(project, store, task_id, contract)
    if workload_problem:
        raise ContractRejected("workload_preflight", workload_problem)
    problem = source_file_scope_problem(store, task_id, contract)
    if problem:
        raise ContractRejected("contract_policy_conflict", problem)


def _require_feasible(project: Path, task_id: str, contract: ChangeContract) -> None:
    """Defense in depth: admission already checks this, but a provider never starts on a contract that cannot be satisfied."""
    report = check_contract_feasibility(project, contract)
    if not report.feasible:
        raise ContractRejected("contract_policy_conflict", report.message(task_id, contract))


def contract_for_candidate(
    store: Store, task_id: str, candidate_sha: str, project: Path
) -> BoundChangeContract:
    existing = store.contract_binding(task_id, candidate_sha)
    if existing is not None:
        return _require_candidate_workload_scope(
            store, project, task_id, bound_contract_from_record(dict(existing))
        )

    frozen = store.task_contract(task_id)
    if frozen is not None:
        base = bound_contract_from_record(dict(frozen))
        inherited = (
            _inherited_baseline(store, project, task_id, candidate_sha)
            if store.task_baseline(task_id)
            else None
        )
        baseline = inherited or str(frozen["baseline_sha"])
        candidate_bound = replace(base, baseline_sha=baseline, candidate_sha=candidate_sha)
        _require_audited_manifest(store, project, task_id, candidate_bound, baseline)
        store.bind_contract(
            task_id, candidate_sha, baseline, base.version, base.digest, base.canonical_json
        )
        return _require_candidate_workload_scope(store, project, task_id, candidate_bound, manifest_verified=True)

    task_baseline = store.task_baseline(task_id)
    # Without a recorded task baseline (legacy/synthetic runs) there is no stable base to inherit: diff against the parent.
    inherited = (
        _inherited_baseline(store, project, task_id, candidate_sha) if task_baseline else None
    )
    baseline_sha = inherited or task_baseline or _candidate_parent(project, candidate_sha)
    bound = bind_contract(project, task_id, baseline_sha=baseline_sha, candidate_sha=candidate_sha)
    _require_audited_manifest(store, project, task_id, bound, baseline_sha)
    store.bind_contract(
        task_id,
        candidate_sha,
        bound.baseline_sha,
        bound.version,
        bound.digest,
        bound.canonical_json,
    )
    return _require_candidate_workload_scope(store, project, task_id, bound, manifest_verified=True)


def _require_candidate_workload_scope(
    store: Store,
    project: Path,
    task_id: str,
    bound: BoundChangeContract,
    *,
    manifest_verified: bool = False,
) -> BoundChangeContract:
    from .workload_preflight import candidate_admission_problem

    if not manifest_verified:
        _require_audited_manifest(store, project, task_id, bound, bound.baseline_sha)
    problem = candidate_admission_problem(
        project, store, task_id, bound.baseline_sha, str(bound.candidate_sha or "")
    )
    if problem:
        raise ContractRejected("workload_scope", problem)
    return bound


def _require_audited_manifest(
    store: Store, project: Path, task: str, bound: BoundChangeContract, baseline: str | None,
) -> None:
    reference = bound.contract.scope_manifest_ref
    if reference is None:
        return
    try:
        if not baseline:
            raise ContractError("a manifest-bound contract requires a baseline")
        manifest = contract_scope_manifest(project, baseline, reference)
        writable = (*bound.contract.allowed_files, *bound.contract.allowed_generated_files, *bound.contract.approved_scope_expansions)
        if set(writable) != set(dict(manifest.files)):
            raise ContractError("manifest paths differ from the bound write scope")
        reference_digest = hashlib.sha256(reference.encode("utf-8")).hexdigest()
        for row in store.task_audit_events("task.contract_rebound", task):
            event = json.loads(row["payload"])
            if (event.get("operator_action") in {"REBIND_MANIFEST", "ADD_REQUIRED_TESTS"}
                    and event.get("new_digest") == bound.digest
                    and event.get("manifest_reference_digest") == reference_digest
                    and event.get("manifest_blob") == manifest.blob_sha):
                break
        else:
            raise ContractRejected("manifest_rebind_required", "no audited operator binding matches the manifest and contract")
    except ContractRejected:
        raise
    except (ContractError, ValueError, TypeError, AttributeError) as exc:
        raise ContractRejected("manifest_scope_invalid", str(exc)) from exc
    if bound.candidate_sha:
        from .scoped_validation import candidate_operation_problem

        if problem := candidate_operation_problem(project, baseline, bound.candidate_sha, dict(manifest.files)):
            raise ContractRejected("scope_operation_not_approved", problem)


def _inherited_baseline(
    store: Store, project: Path, task_id: str, candidate_sha: str
) -> str | None:
    """The baseline this candidate inherits from the same task's earlier bindings, or None to keep the original baseline.

    A rebase moves a task's base to the integration tip and binds the rebased candidate to it. A later candidate on the same
    worktree (remediation) descends from the rebased commit, so diffing it against the original baseline would count everything
    the integration ref gained in between as the task's own change.

    Fail-closed: the answer is a baseline only when it cannot hide task-owned changes. A binding qualifies when it belongs to this
    task, its candidate is a strict ancestor of this candidate, its baseline is a strict ancestor of its own candidate, and its
    baseline contains none of the task's own candidates (a base that includes earlier task work would hide it). If the
    qualifying bindings disagree on the baseline and are not a single ancestry chain (so the newest is ambiguous), nothing is
    inherited and the caller keeps the original, older baseline, which can only over-report changes, never hide them.
    """
    git = GitWorkspace(project)

    def is_ancestor(older: str, newer: str) -> bool:
        if older == newer:
            return False
        code = git.run("merge-base", "--is-ancestor", older, newer, check=False).returncode
        if code not in (0, 1):  # a missing/corrupt object is "unknown", never "not an ancestor"
            raise GitError(f"cannot establish ancestry of {older} and {newer}")
        return code == 0

    rows = store.conn.execute(
        "SELECT candidate_sha, baseline_sha FROM contract_bindings WHERE task_id=? AND baseline_sha IS NOT NULL ORDER BY created_at, rowid",
        (task_id,),
    ).fetchall()
    own_candidates = sorted(
        {
            str(r[0])
            for r in store.conn.execute("SELECT sha FROM candidates WHERE task_id=?", (task_id,))
        }
        | {str(row["candidate_sha"]) for row in rows}
    )
    qualifying: list[tuple[str, str]] = []
    try:
        for row in rows:
            previous, baseline = str(row["candidate_sha"]), str(row["baseline_sha"])
            if not (is_ancestor(previous, candidate_sha) and is_ancestor(baseline, previous)):
                continue
            if any(own == baseline or is_ancestor(own, baseline) for own in own_candidates):
                continue
            qualifying.append((previous, baseline))
        if not qualifying:
            return None
        if len({baseline for _, baseline in qualifying}) == 1:
            return qualifying[0][1]
        for previous, baseline in qualifying:  # the binding built on by every other qualifying one
            if all(other == previous or is_ancestor(other, previous) for other, _ in qualifying):
                return baseline
    except (GitError, OSError):
        return None
    return None


def _candidate_parent(project: Path, candidate_sha: str) -> str | None:
    try:
        workspace = GitWorkspace(project)
        parts = (
            workspace.run("rev-list", "--parents", "-n", "1", candidate_sha).stdout.strip().split()
        )
    except (GitError, OSError):
        return None
    return parts[1] if len(parts) > 1 else None
