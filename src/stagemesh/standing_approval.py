"""Owner standing approval of one exact task contract, reused for each newly frozen plan inside its file scope.

The owner records one standing approval per task. It binds the task's frozen contract digest (which covers the OpenSpec
references and the file manifest) to the configured approval authority. When a plan is regenerated, StageMesh may record the
ordinary accountable approval for that plan only if every condition below holds; otherwise the task still needs a new owner
decision. Nothing here approves anything the owner has not already approved: the ordinary receipt carries the configured
approver, and a separate audit event names the standing receipt it was derived from.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from pathlib import Path

from .contracts import _matches
from .persistence import Store
from .spec_planning import (
    APPROVAL_BINDING_STALE,
    APPROVAL_MISSING,
    PROVIDER_PROCESS_ENV,
    ApprovalAuthority,
    PlanningApprovalRefusal,
    PlanningSpec,
    load_planning_artifacts,
    load_planning_challenge,
    protected_approval_policy,
    record_planning_approval,
    validate_planning_challenge,
    validate_planning_spec,
)

STANDING_APPROVAL_EVENT = "planning_standing_approval_recorded"
STANDING_APPLIED_EVENT = "planning_standing_approval_applied"
STANDING_NOT_APPLIED_EVENT = "planning_standing_approval_not_applied"
STANDING_VERSION = 1
_REUSABLE_REFUSALS = frozenset({APPROVAL_MISSING, APPROVAL_BINDING_STALE})


def record_standing_approval(store: Store, task_id: str, *, authority: ApprovalAuthority | None) -> dict[str, object]:
    """Operator-only: bind the owner's approval to this task's exact frozen contract digest."""
    if os.environ.get(PROVIDER_PROCESS_ENV):
        raise PlanningApprovalRefusal(
            "operator_decision", "a standing approval is an operator decision; it cannot run inside a provider process"
        )
    if authority is None:
        raise PlanningApprovalRefusal(
            "approval_authority_missing", "no approval_authority is configured under planning_gate", "repair_approval_authority"
        )
    contract = store.task_contract(task_id)
    if contract is None:
        raise PlanningApprovalRefusal("task_identity_unbound", f"task {task_id} has no bound contract to approve")
    payload = {
        "version": STANDING_VERSION,
        "task_id": task_id,
        "contract_hash": str(contract["digest"]),
        "authority_id": authority.authority_id,
        "authority_hash": authority.digest,
        "approver_id": authority.approver_id,
        "receipt_id": f"standing-{uuid.uuid4().hex}",
    }
    existing = _latest_standing(store, task_id)
    if existing is not None and all(existing.get(key) == payload[key] for key in payload if key != "receipt_id"):
        return {**existing, "receipt_recorded": False}
    store.add_audit_event(STANDING_APPROVAL_EVENT, payload)
    return {**payload, "receipt_recorded": True}


def _latest_standing(store: Store, task_id: str) -> dict[str, object] | None:
    latest: dict[str, object] | None = None
    for row in store.task_audit_events(STANDING_APPROVAL_EVENT, task_id):
        try:
            payload = json.loads(row["payload"])
        except ValueError:
            continue
        if isinstance(payload, dict):
            latest = payload
    return latest


def _scope_problem(contract: Mapping[str, object], spec: PlanningSpec) -> str | None:
    try:
        scope = json.loads(str(contract["canonical_json"]))
        allowed = tuple(str(item) for item in scope.get("allowed_files", ("**",)))
        forbidden = tuple(str(item) for item in scope.get("forbidden_files", ()))
    except (TypeError, ValueError, AttributeError):
        return "contract_scope_unreadable"
    outside = [path for path in spec.affected_paths if not _matches(path, allowed) or _matches(path, forbidden)]
    if outside:
        return "plan_exceeds_approved_file_scope: " + ", ".join(sorted(outside)[:5])
    return None


def _challenge_problem(project: Path, task_id: str) -> str | None:
    challenge, _ = validate_planning_challenge(load_planning_challenge(project, task_id))
    if challenge is None:
        return "no_valid_challenge"
    if challenge.verdict != "accept" or challenge.required_decisions or challenge.decision_requests:
        return "challenge_requires_owner_decision"
    return None


def standing_reuse_problem(store: Store, project: Path, task_id: str) -> tuple[str | None, dict[str, object] | None]:
    """Return (why a new owner decision is required, or None when the standing approval covers the current plan)."""
    authority, require_challenge, refusal = protected_approval_policy(project)
    if refusal is not None or authority is None:
        return "approval_authority_unavailable", None
    standing = _latest_standing(store, task_id)
    if standing is None:
        return "no_standing_approval", None
    contract = store.task_contract(task_id)
    baseline = store.task_baseline(task_id)
    if contract is None or baseline is None:
        return "task_identity_unbound", standing
    if standing.get("version") != STANDING_VERSION or standing.get("contract_hash") != str(contract["digest"]):
        return "contract_changed_since_standing_approval", standing
    if standing.get("authority_hash") != authority.digest or standing.get("approver_id") != authority.approver_id:
        return "approval_authority_changed", standing
    spec_payload, _ = load_planning_artifacts(project, task_id)
    spec, _ = validate_planning_spec(spec_payload)
    if spec is None:
        return "no_valid_plan", standing
    if spec.contract_hash != str(contract["digest"]) or spec.baseline_sha != baseline:
        return "plan_not_bound_to_current_contract_and_baseline", standing
    problem = _scope_problem(contract, spec) or (_challenge_problem(project, task_id) if require_challenge else None)
    return problem, standing


def apply_standing_approval(store: Store, project: Path, task_id: str) -> dict[str, object] | None:
    """Record the ordinary approval for the current plan when the standing approval covers it; None when it does not."""
    if os.environ.get(PROVIDER_PROCESS_ENV):
        return None
    problem, standing = standing_reuse_problem(store, project, task_id)
    if problem is not None or standing is None:
        if standing is not None:
            store.add_audit_event(STANDING_NOT_APPLIED_EVENT, {"task_id": task_id, "reason": problem})
        return None
    authority, require_challenge, _ = protected_approval_policy(project)
    try:
        report = record_planning_approval(store, project, task_id, authority=authority, require_challenge=require_challenge)
    except PlanningApprovalRefusal as exc:
        store.add_audit_event(STANDING_NOT_APPLIED_EVENT, {"task_id": task_id, "reason": exc.code})
        return None
    store.add_audit_event(STANDING_APPLIED_EVENT, {
        "task_id": task_id, "standing_receipt_id": standing["receipt_id"], "approval_receipt_id": report["receipt_id"],
        "planning_spec_hash": report["planning_spec_hash"], "baseline_sha": report["baseline_sha"],
    })
    return dict(report)
