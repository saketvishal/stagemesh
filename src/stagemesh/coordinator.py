from __future__ import annotations

import json
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .audit import record_audit
from .auto_plan import outside_label_selector
from .baseline import resolve_integration_ref
from .block_kinds import BlockKind, block_kind_for, record_block, runtime_fingerprint
from .browser_evidence import (
    BrowserEvidenceError,
    browser_evidence_expansion_recipe,
    browser_evidence_recheck_requirement,
    ensure_browser_evidence_remediation,
    expand_browser_evidence,
    invalidated_browser_recapture_recipe,
    recapture_invalidated_browser_evidence,
    retire_unverified_browser_failure,
)
from .concurrency import IntegrationLockTimeout
from .config import ConfigValidationError, load_config
from .contract_binding import contract_for_candidate
from .contracts import ContractError, _matches, bind_contract, task_contract_path
from .diagnosis import (
    CONTRACT_SCOPE,
    DIAGNOSIS_EVENT,
    DIAGNOSIS_STOP_EVENT,
    PROVIDER_NO_PROGRESS,
    STALE_BASELINE,
    VALIDATION_GATE,
    Diagnosis,
    DiagnosisPolicy,
    diagnose,
    normalize,
)
from .domain import EvidenceKind, EvidenceStatus, ExecutionKind, ExecutionStatus, Stage, TaskStatus
from .efficiency import BudgetPolicy, record_provider_call, take_call_usage
from .execution import Executor, FakeExecutor
from .workload_preflight import WorkloadPreflightError, require_frozen_workload_selection
from .execution_ownership import execution_tree_unresolved
from .git import GitError, GitWorkspace
from .integration import Integrator
from .integration_recovery import (
    DEFAULT_MAX_RECOVERIES,
    _conflict_files,
    base_relation,
    block_with_decision,
    build_context,
    classify_integration_failure,
    record_decision,
    record_recovery,
    recoveries,
)
from .lifecycle import evidence_allows_advance
from .outbound_lifecycle import outcomes, sync_outbound_outcomes
from .objective_delivery import check_objective_delivery
from .persistence import Store
from .process_identity import classify_process, process_identity
from .provider_pool import pool_exhaustion_evidence
from .queue_control import OperatorStopRequested
from .recovery import RecoveryRefusal, advance_baseline, rebaseline_task
from .recovery_decision import (
    ENVIRONMENT_BLOCKED,
    INCONCLUSIVE_VALIDATION,
    JUDGMENT_REQUIRED,
    REMEDIATION_EXHAUSTED,
    DecisionAdvisor,
    RecoveryAction,
    RecoveryAttempt,
    RecoveryContext,
    RecoveryDecision,
    decide,
)
from .redaction import sanitize_provider_output
from .remediation import RemediationPolicy, finding_identity
from .remediation_recovery import (
    MAX_EXHAUSTION_ROUNDS,
    ROUND_EVENT,
    SWITCH_EVENT,
    judgment_reason,
    producers_of_failed_candidates,
    rounds,
    stalled_since_last_round,
)
from .research_context import research_scope_gate
from .review import (
    ROLE_ADVERSE,
    ROLE_NORMAL,
    Reviewer,
    adverse_gate,
    independent_review_verified,
    latest_review_role_evidence,
    review_failure_requires_remediation,
)
from .review_disposition import (
    UNRESOLVED_EVENT,
    AdverseSummary,
    recheck_review_authorized,
    reconcile_withdrawals,
    unresolved_adverse_review_findings,
)
from .review_remediation import (
    CODE_CHANGE,
    EXTERNAL_EVIDENCE,
    HUMAN_DECISION,
    VALIDATION,
    remediation_summary,
    review_remediations,
)
from .scheduling import Scheduler
from .spec_planning import (
    BOUNDARY_IMPLEMENTATION,
    BOUNDARY_INTEGRATION,
    BOUNDARY_PICKUP,
    BOUNDARY_RECOVERY,
    BOUNDARY_REVIEW,
    check_accountable_approval,
    protected_approval_policy,
    refusal_detail,
)
from .stage_dispatch import connected_dispatch_database, stage_dispatch_lock
from .task_completion import record_task_owner_state
from .task_selection import contract_state
from .validation import Validator, current_validation_outcome, current_validation_status
from .workspace_guard import (
    EXTERNAL_WORKSPACE_MUTATION,
    WorkspaceMutation,
    verify_candidate_workspace,
)
from .workspaces import (
    NO_IMPLEMENTATION_CHANGE,
    advance_worktree_generation,
    restore_worktree_generation,
)


def _is_workspace_mutation_reason(reason: str | None) -> bool:
    return bool(reason) and EXTERNAL_WORKSPACE_MUTATION in str(reason)


@dataclass(frozen=True)
class TargetSelection:
    task_id: str


class TargetSelectionError(ValueError):
    pass


def retained_stage_identity(store: Store, task_id: str) -> tuple[str, str] | None:
    """Select only previously admitted deterministic work without an exact failed receipt."""
    task = store.get_task(task_id)
    if task is None or task["status"] != TaskStatus.OPEN:
        return None
    stage = str(task["stage"])
    kind = {Stage.VALIDATE: EvidenceKind.VALIDATION, Stage.INTEGRATE: EvidenceKind.INTEGRATION}.get(stage)
    if kind is None:
        return None
    candidate = store.latest_candidate(task_id)
    if candidate is None or not candidate["durable_handoff"]:
        return None
    sha = str(candidate["sha"])
    bound = store.contract_binding(task_id, sha) or store.task_contract(task_id)
    if bound is None or store.has_bound_evidence(task_id, sha, kind, bound["digest"], EvidenceStatus.FAILED):
        return None
    return stage, sha


# Review infrastructure failures that another reviewer attempt cannot fix; they become a typed block instead of an idle task.
_UNRECOVERABLE_REVIEW_FAILURES = (
    "capability_unavailable",
    "skill_pack_unavailable",
    "agent_policy_unavailable",
    "provider_not_authorized",
    "invalid_contract",
    "review workspace",
)


class Coordinator:
    retained_stage: tuple[str, str] | None = None

    def __init__(
        self,
        store: Store,
        project: Path,
        executor: Executor | None = None,
        validator: Validator | None = None,
        reviewer: Reviewer | None = None,
        integrator: Integrator | None = None,
        remediation_policy: RemediationPolicy | None = None,
        target: TargetSelection | None = None,
        require_independent_review: bool = False,
        worker_id: str = "local-worker",
        diagnosis_policy: DiagnosisPolicy | None = None,
        guard: Any | None = None,
        outbound_sync: Any | None = None,
        outbound_sources: frozenset[str] = frozenset(),
        max_integration_recoveries: int = DEFAULT_MAX_RECOVERIES,
        recovery_advisor: DecisionAdvisor | None = None,
        budget_policy: BudgetPolicy | None = None,
        adverse_policy: Any | None = None,
    ):
        self.max_integration_recoveries = max_integration_recoveries
        self.recovery_advisor = recovery_advisor  # only consulted for contexts the deterministic rules leave ambiguous
        self.guard = guard  # optional autonomy supervisor: allow(), integration_verified(), recover_unknown(), execution_finished(), candidate_committed()
        self.worker_id = worker_id
        self.diagnosis_policy = diagnosis_policy or DiagnosisPolicy()
        self.budget_policy = budget_policy or BudgetPolicy()
        self.store = store
        self.project = Path(project)
        self.executor = executor or FakeExecutor()
        self.validator = validator or Validator()
        self.require_independent_review = require_independent_review
        self.reviewer = reviewer or Reviewer(require_independent=require_independent_review)
        self.integrator = integrator or Integrator(require_independent_review=require_independent_review)
        self.remediation_policy = remediation_policy or RemediationPolicy()
        self.target = target
        self.required_label: str | None = None  # the run's --label selector, enforced again at actual stage admission
        self.adverse_policy = adverse_policy
        self.adverse_override: dict[str, str] | None = None
        self.last_adverse_block: tuple[str, ...] | None = None
        self.outbound_sync = outbound_sync
        self.outbound_sources = outbound_sources
        self.last_approval_refusals: list[dict[str, Any]] = []
        self.last_objective_refusals: list[dict[str, Any]] = []

    def _objective_refused(self, task_id: str, candidate_sha: str | None, boundary: str) -> bool:
        decision = check_objective_delivery(self.store, self.project, task_id, candidate_sha or "", boundary=boundary)
        if decision is None or decision.allowed:
            return False
        self.last_objective_refusals.append({"task_id": task_id, "candidate_sha": candidate_sha, "reason": decision.reason,
                                             "detail": decision.detail, "owner": decision.owner, "receipt_digest": decision.receipt_digest})
        return True

    def _approval_refused(
        self,
        task_id: str,
        boundary: str,
        *,
        candidate_sha: str | None = None,
        implementers: tuple[str, ...] = (),
        required_roles: tuple[str, ...] | None = None,
    ) -> bool:
        """Accountable-approval gate for one boundary; legacy projects (no approval_authority) are never refused.

        A refusal is durable evidence only: no claim, execution, task stage, candidate, or worktree is touched.
        """
        authority, _, refusal = protected_approval_policy(self.project)
        if authority is None and refusal is None:
            return False  # legacy project: no accountable approval is configured
        contract_hash: str | None = None
        baseline_sha: str | None = None
        if self.store.task_contract(task_id) is None:  # not bound yet: the on-disk contract is what will be bound
            try:
                bound = bind_contract(self.project, task_id)
                contract_hash = bound.digest
                baseline_sha = self.store.task_baseline(task_id) or GitWorkspace(self.project).head()
            except (OSError, ValueError, ContractError, GitError):
                contract_hash = None
                baseline_sha = None
        decision = check_accountable_approval(
            self.store, self.project, task_id, boundary,
            candidate_sha=candidate_sha, implementers=implementers, required_roles=required_roles,
            contract_hash=contract_hash, baseline_sha=baseline_sha,
            record_refusal=boundary != BOUNDARY_PICKUP,
        )
        if boundary == BOUNDARY_PICKUP and decision is not None and not decision.allowed:
            decision = self._reuse_standing_approval(task_id, decision, contract_hash, baseline_sha)
        if decision is None or decision.allowed:
            return False
        self.last_approval_refusals.append({"task_id": task_id, **refusal_detail(decision, boundary, candidate_sha)})
        return True

    def _reuse_standing_approval(self, task_id, decision, contract_hash, baseline_sha):
        """A plan inside the owner's standing approval needs no new decision; anything else is recorded and refused."""
        from .spec_planning import APPROVAL_BINDING_STALE, APPROVAL_MISSING, _record_refusal
        from .standing_approval import apply_standing_approval

        if decision.reason in {APPROVAL_MISSING, APPROVAL_BINDING_STALE} and apply_standing_approval(
            self.store, self.project, task_id
        ) is not None:
            return check_accountable_approval(
                self.store, self.project, task_id, BOUNDARY_PICKUP,
                contract_hash=contract_hash, baseline_sha=baseline_sha,
            )
        _record_refusal(self.store, task_id, BOUNDARY_PICKUP, None, decision)
        return decision

    def _possible_implementation_actors(self, task_id: str) -> tuple[str, ...]:
        """Every provider the executor could select for this dispatch, so a conflicting one is refused before any process starts."""
        pool = getattr(self.executor, "pool", None)
        evaluate = getattr(pool, "evaluate", None)
        if callable(evaluate):
            try:
                names = tuple(str(item.provider) for item in evaluate(self.store, str(Stage.IMPLEMENT), task_id) if item.eligible)
            except Exception:  # noqa: BLE001 - an unreadable pool must not shrink the conflict check
                names = tuple(str(name) for name in getattr(pool, "adapters", {}))
            if names:
                return names
        return (str(self.executor.name),)

    def recover(self) -> None:
        for execution in self.store.running_executions():
            if not self._target_allows(str(execution["task_id"])):
                continue
            if execution_tree_unresolved(execution):
                continue  # parent death or a DONE task does not establish child-tree cleanup
            task = self.store.get_task(str(execution["task_id"]))
            if task is not None and (task["status"] == TaskStatus.DONE or task["stage"] == Stage.DONE):
                self.store.mark_orphan_running_execution_failed(execution["id"], "TASK_ALREADY_DONE")
                continue
            if self._execution_claim_is_missing_or_inactive(execution):
                saved = self.store.execution_process_identity(execution["id"])
                state = classify_process(saved, process_identity(saved.pid))
                if state == "DEAD":
                    self.store.mark_orphan_running_execution_failed(execution["id"], "INACTIVE_CLAIM_DEAD_PROCESS")
                continue
            if execution["kind"] != "IMPLEMENTATION":
                continue
            saved = self.store.execution_process_identity(execution["id"])
            state = classify_process(saved, process_identity(saved.pid))
            if state != "DEAD":
                continue
            self.store.recover_stale_execution_claim(execution["id"], "DEAD_PROCESS_IDENTITY")

    def _execution_claim_is_missing_or_inactive(self, execution) -> bool:
        return not self.store.has_active_claim_for_execution(execution["id"])

    def validate_target(self) -> None:
        if self.target is None:
            return
        task_id = self.target.task_id
        task = self.store.get_task(task_id)
        if task is None:
            raise TargetSelectionError(f"target task does not exist: {task_id}")
        if task["status"] == TaskStatus.BLOCKED:
            raise TargetSelectionError(f"target task is blocked: {task_id}")
        if task["status"] == TaskStatus.DONE or task["stage"] == Stage.DONE:
            raise TargetSelectionError(f"target task is done: {task_id}")
        decision = Scheduler(self.store).decision(task_id)
        if not decision.eligible:
            raise TargetSelectionError(f"target task is not eligible: {task_id} ({decision.reason})")

    def tick(self) -> int:
        self.validate_target()
        self.recover()
        self.last_execution_refusals: list[dict[str, Any]] = []
        self.last_approval_refusals = []
        self.last_objective_refusals = []
        progressed = 0
        before = outcomes(self._selected_tasks()) if self.outbound_sync is not None else {}
        for task in self._selected_tasks():
            if task["status"] == "DONE" or task["stage"] == Stage.DONE:
                continue
            if not Scheduler(self.store).decision(task["id"]).eligible:
                continue
            progressed += self._advance_task(task["id"])
        self._sync_outbound(before)
        return progressed

    def _sync_outbound(self, before: dict[str, str]) -> None:
        """Publish DONE/BLOCKED transitions of GitHub-sourced tasks; failures are recorded and never alter local state."""
        if self.outbound_sync is None or not self.outbound_sources:
            return
        after = outcomes(self._selected_tasks())
        sync_outbound_outcomes(
            self.store,
            self.outbound_sync,
            self.outbound_sources,
            self._selected_tasks(),
            {task_id: outcome for task_id, outcome in after.items() if before.get(task_id) != outcome},
        )

    def _selected_tasks(self):
        if self.target is None:
            return self.store.tasks()
        task = self.store.get_task(self.target.task_id)
        return [task] if task is not None else []

    def _target_allows(self, task_id: str) -> bool:
        return self.target is None or self.target.task_id == task_id

    def _advance_task(self, task_id: str) -> int:
        entered = False
        try:
            admission = nullcontext()
            database = connected_dispatch_database(self.store.conn)
            if database is not None:
                admission = stage_dispatch_lock(database, task_id).hold(f"stage:{task_id}")
            with admission:
                entered = True
                return self._advance_task_owned(task_id)
        except WorkloadPreflightError as exc:
            self.last_execution_refusals = [{
                "task_id": task_id, "execution_ids": [], "kinds": [],
                "reason_code": exc.code, "reason": str(exc),
            }]
            return 0
        except (IntegrationLockTimeout, OSError):
            if entered:
                raise  # a stage's own integration timeout is not an admission refusal
            if not hasattr(self, "last_execution_refusals"):
                self.last_execution_refusals = []
            self.last_execution_refusals.append({
                "task_id": task_id, "execution_ids": [], "kinds": [],
                "reason_code": "stage_dispatch_unavailable",
                "reason": "task stage dispatch lock is unavailable; not starting another stage",
            })
            return 0

    def _advance_task_owned(self, task_id: str) -> int:
        from .auto_plan import task_labels
        from .selection_scope import ScopeError, drains_candidate, record_task, refresh

        require_frozen_workload_selection(self.project, self.store, task_id)
        try:
            before_refresh = self.store.get_task(task_id)
            scope = getattr(self.store, "selection_scope", None)
            # A committed revocation since selection wins over this attempt.
            # Do not erase another source publisher's negative evidence by
            # refreshing from a potentially older remote response first.
            if (before_refresh is not None and self.required_label
                    and self.required_label.casefold() not in {x.casefold() for x in task_labels(self.store, before_refresh)}
                    and not (scope and drains_candidate(self.store, before_refresh, scope))):
                raise ScopeError("label removed after selection; stage admission refused")
            refresh(self.store)
        except ScopeError as exc:
            self.last_execution_refusals = [{"task_id": task_id, "execution_ids": [], "kinds": [],
                "reason_code": "stage_dispatch_ineligible", "reason": str(exc)}]
            return 0
        task = self.store.get_task(task_id)
        if task is None:
            return 0
        decision = Scheduler(self.store).decision(task_id)
        if not decision.eligible:
            if not hasattr(self, "last_execution_refusals"):
                self.last_execution_refusals = []
            self.last_execution_refusals.append({
                "task_id": task_id, "execution_ids": [], "kinds": [],
                "reason_code": "stage_dispatch_ineligible",
                "reason": f"task is no longer eligible at stage dispatch: {decision.reason}",
            })
            return 0
        if outside_label_selector(self.store, task, self.required_label):
            if not hasattr(self, "last_execution_refusals"):
                self.last_execution_refusals = []
            self.last_execution_refusals.append({
                "task_id": task_id, "execution_ids": [], "kinds": [],
                "reason_code": "stage_dispatch_ineligible",
                "reason": f"task no longer carries the active label selector {self.required_label!r} at stage dispatch",
            })
            return 0
        # Selection can precede another connection's ownership publication.
        # Recovery has already removed only owners proven dead; never start a
        # new stage over any remaining owner, including claimless cleanup fences.
        owners = self.store.conn.execute(
            "SELECT id, kind FROM executions WHERE task_id=? AND status='RUNNING' ORDER BY id",
            (task_id,),
        ).fetchall()
        if (owners and task["stage"] == Stage.IMPLEMENT
                and all(row["kind"] == ExecutionKind.IMPLEMENTATION for row in owners)
                and callable(getattr(self.guard, "recover_unknown", None))):
            # The explicit implementation policy may preserve an old worktree
            # and fence its output. Never apply it over a validation tree.
            self._implementation_may_still_run(task_id)
            owners = self.store.conn.execute(
                "SELECT id, kind FROM executions WHERE task_id=? AND status='RUNNING' ORDER BY id", (task_id,),
            ).fetchall()
        if owners:
            if not hasattr(self, "last_execution_refusals"):
                self.last_execution_refusals = []
            self.last_execution_refusals.append({
                "task_id": task_id,
                "execution_ids": [str(row["id"]) for row in owners],
                "kinds": sorted({str(row["kind"]) for row in owners}),
                "reason": "task has an existing live or unknown stage execution",
            })
            return 0
        stage = Stage(task["stage"])
        if self.retained_stage is not None and (
            str(stage) != self.retained_stage[0] or self.retained_stage != retained_stage_identity(self.store, task_id)
        ):
            self.last_execution_refusals = [{
                "task_id": task_id, "execution_ids": [], "kinds": [],
                "reason_code": "stage_dispatch_ineligible",
                "reason": "retained deterministic stage or exact candidate changed",
            }]
            return 0
        record_task(self.store, task_id)
        if self.store.task_contract(task_id) is not None or task_contract_path(self.project, task_id) is not None:
            state = contract_state(self.store, self.project, task_id, auto_plan=False)
            if state != "valid":
                record_block(self.store, task_id, BlockKind.HUMAN_DECISION,
                    f"invalid_contract: {state}; code remediation cannot change the frozen contract",
                    stage=str(stage), detail={"failure_code": "invalid_contract"})
                return 1
        if self.retained_stage is not None and self._approval_refused(task_id, BOUNDARY_PICKUP):
            return 0
        if stage is Stage.PLAN:
            if self._approval_refused(task_id, BOUNDARY_PICKUP):
                return 0
            self.store.advance_task(task_id, Stage.IMPLEMENT)
            record_audit(self.store, "task.advance", {"task_id": task_id, "stage": Stage.IMPLEMENT})
            record_task_owner_state(self.store, task_id, "task_advanced", self.project)
            return 1
        if stage is Stage.IMPLEMENT:
            if self._reroute_evidence_remediation(task_id):
                return 1
            if self._implementation_may_still_run(task_id):
                return 0
            if self._provider_stalled(task_id):
                return 1
            resumed = self.store.conn.execute(
                "SELECT 1 FROM executions WHERE task_id=? AND kind=? LIMIT 1", (task_id, ExecutionKind.IMPLEMENTATION)
            ).fetchone()
            if self._approval_refused(
                task_id,
                BOUNDARY_RECOVERY if resumed is not None else BOUNDARY_IMPLEMENTATION,
                implementers=self._possible_implementation_actors(task_id),
            ):
                return 0  # before the claim and before any process: nothing is acquired, started, or released
            worker_id = self.worker_id
            require_frozen_workload_selection(self.project, self.store, task_id)
            claim_id = (self.store.acquire_claim(task_id, worker_id,
                admission_check=lambda: not outside_label_selector(self.store, self.store.get_task(task_id), self.required_label))
                if self.required_label or getattr(self.store, "selection_scope", None)
                else self.store.acquire_claim(task_id, worker_id))
            if claim_id is None:
                return 0
            record_audit(
                self.store,
                "task.claimed",
                {
                    "task_id": task_id,
                    "claim_id": claim_id,
                    "worker_id": worker_id,
                    "claim_type": "IMPLEMENTATION",
                    "executor": self.executor.name,
                },
            )
            previous_candidate = self.store.latest_candidate(task_id)
            previous_candidate_sha = None if previous_candidate is None else str(previous_candidate["sha"])
            try:
                require_frozen_workload_selection(self.project, self.store, task_id)
                result = self.executor.run(self.store, task_id, claim_id, self.project)
            except OperatorStopRequested as exc:
                if not exc.cleanup_complete:
                    execution = self.store.latest_execution_for_claim(claim_id)
                    from .provider_operations import recovery_problem
                    if execution is not None and recovery_problem(self.store, execution_id=str(execution["id"])) is None:
                        self.store.retain_execution_for_cleanup(str(execution["id"]), str(exc))
                    raise
                execution = self.store.latest_execution_for_claim(claim_id)
                if execution is not None and execution["status"] == ExecutionStatus.RUNNING:
                    self.store.finish_execution(execution["id"], ExecutionStatus.FAILED, result="operator_stop")
                self._release_unsuccessful_implementation(task_id, claim_id, status="STOPPED", reason="operator_stop",
                    candidate_sha=None, durable_handoff=False)
                raise
            except WorkloadPreflightError:
                self.store.release_claim(claim_id)
                raise
            except Exception as exc:  # noqa: BLE001 - provider crashes must release implementation claims.
                self._release_unsuccessful_implementation(
                    task_id,
                    claim_id,
                    status="EXCEPTION",
                    reason=f"{type(exc).__name__}: {exc}",
                    candidate_sha=None,
                    durable_handoff=False,
                )
                return 0
            if _is_workspace_mutation_reason(result.failure_reason):
                # The execution's workspace was changed outside StageMesh. Another attempt would run on the same tampered state, so the
                # task stops (blocked) until an operator restores or removes the workspace; nothing from it is adopted.
                self._release_unsuccessful_implementation(
                    task_id, claim_id, status=str(result.status), reason=EXTERNAL_WORKSPACE_MUTATION, candidate_sha=None, durable_handoff=False
                )
                self._block_on_mutation(task_id, "IMPLEMENT")
                return 1
            if result.already_satisfied:
                self.store.release_claim(claim_id)
                if self.guard is not None:
                    self.guard.execution_finished(task_id)
                if self._objective_refused(task_id, result.candidate_sha, "delivery"):
                    return 0
                self.store.advance_task(task_id, Stage.DONE)
                record_audit(
                    self.store,
                    "task.already_satisfied",
                    {
                        "task_id": task_id,
                        "claim_id": claim_id,
                        "executor": self.executor.name,
                        "candidate_sha": None,
                        **(result.satisfaction or {}),
                    },
                )
                record_task_owner_state(self.store, task_id, "task_already_satisfied", self.project)
                return 1
            if result.capacity_failure:
                # Provider is unavailable (not-found, rate-limit, capacity exhausted).
                # Release the claim immediately so the task can be re-dispatched rather
                # than being stranded until lease TTL expires.
                self.store.release_claim(claim_id)
                if self.guard is not None:
                    self.guard.execution_finished(task_id)  # whatever the provider left behind is the owner's, not a second writer's
                record_audit(
                    self.store,
                    "task.capacity_failure",
                    {
                        "task_id": task_id,
                        "claim_id": claim_id,
                        "executor": self.executor.name,
                        "reason": result.failure_reason or "unknown_capacity_failure",
                        **pool_exhaustion_evidence(result.failure_reason, result.provider_attempts),
                    },
                )
                return 0
            if result.status is ExecutionStatus.SUCCEEDED and result.candidate_sha and result.durable_handoff:
                if previous_candidate_sha == result.candidate_sha:
                    self._release_unsuccessful_implementation(
                        task_id,
                        claim_id,
                        status=str(result.status),
                        reason=NO_IMPLEMENTATION_CHANGE,
                        candidate_sha=result.candidate_sha,
                        durable_handoff=result.durable_handoff,
                        provider_attempts=result.provider_attempts,
                        provider_output=result.provider_output,
                    )
                    remediation = self.store.latest_task_remediation(task_id)
                    if remediation is not None and str(remediation["candidate_sha"]) == result.candidate_sha:
                        try:
                            failed_stage = Stage(str(remediation["stage"]))
                        except ValueError:
                            failed_stage = None
                        if failed_stage in {Stage.VALIDATE, Stage.REVIEW, Stage.INTEGRATE}:
                            return self._remediate_or_block(task_id, result.candidate_sha, failed_stage)
                    if self._provider_stalled(task_id):
                        return 1
                    return 0
                from .selection_scope import record_candidate
                record_candidate(self.store, task_id, result.candidate_sha)
                if self.guard is not None:
                    self.guard.candidate_committed(task_id, result.candidate_sha)  # StageMesh's own commit is registered, not inferred
                self.store.advance_task(task_id, Stage.VALIDATE)
                record_audit(
                    self.store,
                    "candidate.produced",
                    {"task_id": task_id, "candidate_sha": result.candidate_sha, "executor": self.executor.name},
                )
                record_task_owner_state(self.store, task_id, "candidate_produced", self.project)
                return 1
            reason = result.failure_reason
            if result.status is ExecutionStatus.SUCCEEDED:
                reason = reason or "implementation_succeeded_without_durable_candidate"
            else:
                reason = reason or "implementation_failed"
            self._release_unsuccessful_implementation(
                task_id,
                claim_id,
                status=str(result.status),
                reason=reason,
                candidate_sha=result.candidate_sha,
                durable_handoff=result.durable_handoff,
                provider_attempts=result.provider_attempts,
                provider_output=result.provider_output,
            )
            # A repeated no-progress failure is answered now (next recovery round or a typed block), not at the next dispatch.
            moved = self.store.get_task(task_id)
            if moved is not None and Stage(moved["stage"]) is Stage.IMPLEMENT and self._provider_stalled(task_id):
                return 1
            return 0
        candidate = self.store.latest_candidate(task_id)
        if candidate is None or not candidate["durable_handoff"]:
            return 0
        sha = str(candidate["sha"])
        if self.retained_stage is not None and sha != self.retained_stage[1]:
            return 0
        if self.guard is not None and not self.guard.allow(stage, task_id, sha):
            return 0  # fail closed: the supervisor recorded why (external mutation, evidence not bound to this candidate, ...)
        recapture_recipe = (
            invalidated_browser_recapture_recipe(self.store, task_id, sha)
            if stage is Stage.REVIEW
            else None
        )
        if recapture_recipe is not None:
            if not self._workspace_intact(
                task_id,
                sha,
                "REVIEW:before_browser_recapture",
                require=(EvidenceKind.VALIDATION,),
            ):
                return 1
            try:
                report = recapture_invalidated_browser_evidence(
                    self.store, self.project, task_id, sha, recapture_recipe
                )
            except Exception as exc:  # noqa: BLE001 - external browser boundary must become a typed block
                record_block(
                    self.store,
                    task_id,
                    BlockKind.RECOVERABLE_OPERATIONAL,
                    f"automatic exact-candidate browser recapture failed: {str(exc)[:500]}",
                    stage=str(stage),
                    candidate_sha=sha,
                    runtime=runtime_fingerprint(self.project),
                    detail={"failure_code": "browser_recapture_failed"},
                )
                return 1
            if report is not None:
                record_audit(
                    self.store,
                    "task.browser_evidence_ready_for_independent_review",
                    {
                        "task_id": task_id,
                        "candidate_sha": sha,
                        "capture_id": report["capture_id"],
                    },
                )
                # Capture is technical evidence, not a second planning approval.
                # Continue into independent review in this same bounded tick.
        prepare = getattr(self.integrator, "refresh_before_verification", None)
        if self.retained_stage is None and stage in {Stage.VALIDATE, Stage.REVIEW} and callable(prepare):
            bound = contract_for_candidate(self.store, task_id, sha, self.project)
            failed = any(self.store.has_bound_evidence(task_id, sha, kind, bound.digest, EvidenceStatus.FAILED)
                         for kind in (EvidenceKind.VALIDATION, EvidenceKind.REVIEW))
            # A replacement SHA must not bypass a persisted failure or its remediation budget.
            if not failed and not self.store.open_findings_for_candidate(task_id, sha):
                required = (EvidenceKind.VALIDATION,) if stage is Stage.REVIEW else ()
                if not self._workspace_intact(task_id, sha, f"{stage}:before_freshness_check", require=required):
                    return 1
                try:
                    refreshed = prepare(self.store, task_id, sha, self.project)
                except WorkspaceMutation:
                    self._block_on_mutation(task_id, str(stage))
                    return 1
                if refreshed:
                    record_audit(self.store, "candidate.refreshed_before_verification", {
                        "task_id": task_id, "from_candidate": sha, "stage": str(stage),
                    })
                    record_task_owner_state(self.store, task_id, "candidate_refreshed_before_verification", self.project)
                    return 1  # the replacement must earn its own validation and review on later ticks
        if stage is Stage.VALIDATE:
            if not self._workspace_intact(task_id, sha, "VALIDATE:before_validation"):
                return 1
            bound = contract_for_candidate(self.store, task_id, sha, self.project)
            try:
                research = load_config(self.project).research
            except ConfigValidationError as exc:
                record_block(
                    self.store, task_id, BlockKind.HUMAN_DECISION,
                    f"research_scope_config_invalid: {str(exc)[:300]}",
                    stage=str(stage), candidate_sha=sha,
                    detail={"failure_code": "research_scope_config_invalid"},
                )
                return 1
            if research is not None and research.enforce_scope:
                scope = research_scope_gate(
                    self.store, task_id, self.project, bound, sha, required=True,
                )
                record_audit(
                    self.store,
                    "research_scope.admission",
                    {
                        "task_id": task_id,
                        "candidate_sha": sha,
                        "baseline_sha": bound.baseline_sha,
                        "contract_digest": bound.digest,
                        "allowed": scope.allowed,
                        "reason": scope.reason,
                        "report_digest": scope.report_digest,
                        "changed_path_count": len(scope.changed_paths),
                        "outside_recommendation": list(scope.outside_recommendation)[:20],
                        "no_touch_violations": list(scope.no_touch_violations)[:20],
                    },
                )
                if not scope.allowed:
                    record_block(
                        self.store, task_id, BlockKind.HUMAN_DECISION,
                        f"{scope.reason}: candidate paths are not admitted by the accepted research scope",
                        stage=str(stage), candidate_sha=sha,
                        detail={
                            "failure_code": scope.reason,
                            "report_digest": scope.report_digest,
                            "outside_recommendation": list(scope.outside_recommendation)[:20],
                            "no_touch_violations": list(scope.no_touch_violations)[:20],
                        },
                    )
                    return 1
            validation_status, retained_failure = current_validation_outcome(self.store, self.project, task_id, sha, bound)
            if validation_status is not EvidenceStatus.PASSED and not retained_failure:
                if self.retained_stage is not None:
                    self.validator.validate(self.store, task_id, sha, self.project, retain_failure=True)
                else:
                    self.validator.validate(self.store, task_id, sha, self.project)
                if not self._workspace_intact(task_id, sha, "VALIDATE:after_validation"):
                    return 1  # the evidence just recorded is not accepted: the task does not advance or remediate on it
                validation_status = current_validation_status(self.store, self.project, task_id, sha, bound)
            if validation_status is EvidenceStatus.FAILED:
                return self._remediate_or_block(task_id, sha, Stage.VALIDATE)
            if validation_status is not EvidenceStatus.PASSED:
                return 0
            return self._advance_with_evidence(task_id, stage, sha, EvidenceKind.VALIDATION, bound.digest)
        if stage is Stage.REVIEW:
            if not self._workspace_intact(task_id, sha, "REVIEW:before_review", require=(EvidenceKind.VALIDATION,)):
                return 1
            bound = contract_for_candidate(self.store, task_id, sha, self.project)
            reconcile_withdrawals(self.store, task_id, sha, bound.digest)
            if not self._review_satisfied(task_id, sha, bound.digest):
                pending = AdverseSummary(tuple(unresolved_adverse_review_findings(self.store, task_id, sha)))
                expansion = browser_evidence_expansion_recipe(
                    self.store,
                    self.project,
                    task_id,
                    sha,
                    [str(item.get("message") or "") for item in pending.findings],
                )
                if expansion is not None:
                    try:
                        report = expand_browser_evidence(
                            self.store, self.project, task_id, sha, expansion
                        )
                    except BrowserEvidenceError as exc:
                        record_block(
                            self.store,
                            task_id,
                            BlockKind.EXTERNAL_DEPENDENCY,
                            "automatic headless browser evidence expansion could not satisfy the retained finding: "
                            + str(exc)[:500],
                            stage=str(Stage.REVIEW),
                            candidate_sha=sha,
                            runtime=runtime_fingerprint(self.project),
                            detail={
                                "failure_code": "browser_evidence_expansion_failed",
                                "requirements": [str(item.get("message") or "") for item in pending.findings][:20],
                            },
                        )
                        return 1
                    record_audit(
                        self.store,
                        "task.browser_evidence_expansion_completed",
                        {
                            "task_id": task_id,
                            "candidate_sha": sha,
                            "capture_id": report["capture_id"],
                            "source_capture_id": expansion.source_capture_id,
                        },
                    )
                    return 1
                browser_recheck = browser_evidence_recheck_requirement(
                    self.store, self.project, task_id, sha, pending.findings
                )
                if pending and not recheck_review_authorized(self.store, task_id, sha) and browser_recheck is None:
                    # An earlier reviewer's adverse finding is still open on this exact candidate. Asking again until someone
                    # passes would only bury it, so no new reviewer runs: the finding is remediated or dispositioned explicitly.
                    record_audit(self.store, UNRESOLVED_EVENT, {
                        "task_id": task_id, "candidate_sha": sha, "reason": pending.reason(),
                        "finding_ids": [item["finding_id"] for item in pending.findings],
                    })
                    return self._remediate_or_block(task_id, sha, Stage.REVIEW)
                preferred_reviewers: tuple[str, ...] = ()
                if browser_recheck is not None:
                    preferred_reviewers = tuple(
                        dict.fromkeys(
                            str(item.get("reviewer") or "")
                            for item in pending.findings
                            if str(item.get("reviewer") or "")
                        )
                    )
                    record_audit(
                        self.store,
                        "task.browser_evidence_recheck_authorized",
                        {
                            "task_id": task_id,
                            "candidate_sha": sha,
                            "capture_id": browser_recheck["capture_id"],
                            "finding_ids": [item["finding_id"] for item in pending.findings],
                            "preferred_reviewers": list(preferred_reviewers),
                        },
                    )
                if self._approval_refused(task_id, BOUNDARY_REVIEW, candidate_sha=sha, required_roles=("implementer",)):
                    return 0  # the reviewer is checked again once selected, still before its process starts
                require_frozen_workload_selection(self.project, self.store, task_id)
                review_status = (
                    self.reviewer.review(
                        self.store,
                        task_id,
                        sha,
                        self.project,
                        preferred_providers=preferred_reviewers,
                    )
                    if preferred_reviewers
                    else self.reviewer.review(self.store, task_id, sha, self.project)
                )
                if not self._workspace_intact(task_id, sha, "REVIEW:after_review", require=(EvidenceKind.VALIDATION,)):
                    return 1
                reconcile_withdrawals(self.store, task_id, sha, bound.digest)
                if (
                    self.adverse_policy is not None
                    and getattr(self.reviewer, "separate_roles", False)
                    and review_status == EvidenceStatus.PASSED
                    and not self._review_satisfied(task_id, sha, bound.digest)
                ):
                    current = latest_review_role_evidence(
                        self.store,
                        task_id,
                        sha,
                        bound.digest,
                        policy_digest=self.adverse_policy.digest(),
                    )
                    if (
                        current.get(ROLE_NORMAL, {}).get("status") == EvidenceStatus.PASSED
                        and ROLE_ADVERSE not in current
                    ):
                        record_task_owner_state(self.store, task_id, "normal_review_completed_adverse_pending", self.project)
                        return 1  # normal completion is progress; the next budget-checked tick earns adverse review
            if self._review_satisfied(task_id, sha, bound.digest):
                return self._advance_with_evidence(task_id, stage, sha, EvidenceKind.REVIEW, bound.digest)
            if review_failure_requires_remediation(
                self.store,
                task_id,
                sha,
                bound.digest,
                policy_digest=self.adverse_policy.digest() if self.adverse_policy is not None else None,
            ):
                return self._remediate_or_block(task_id, sha, Stage.REVIEW)
            if not self._review_satisfied(task_id, sha, bound.digest):
                # Only the latest review evidence says why review is not satisfied now; an older outage must not be reported for it.
                capacity_row = self.store.conn.execute(
                    "SELECT status, payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? ORDER BY rowid DESC LIMIT 1",
                    (task_id, sha, EvidenceKind.REVIEW),
                ).fetchone()
                if capacity_row is not None and str(capacity_row["status"]) != str(EvidenceStatus.CAPACITY):
                    capacity_row = None
                if capacity_row is not None:
                    try:
                        cap_payload = json.loads(capacity_row["payload"])
                    except (TypeError, ValueError):
                        cap_payload = {}
                    failure_reason = cap_payload.get("review_infrastructure_failure") or "review_infrastructure_failure"
                    if failure_reason == "budget_exhausted":
                        record_block(
                            self.store, task_id, BlockKind.RECOVERABLE_OPERATIONAL,
                            str(cap_payload.get("review_budget_reason") or "review provider budget exhausted"),
                            stage=str(stage), candidate_sha=sha, runtime=runtime_fingerprint(self.project),
                            detail={"failure_code": "budget_exhausted"},
                        )
                        return 1
                    if failure_reason in {
                        "authentication_failure",
                        "quota_exceeded",
                        "quota_rate_limit",
                        "provider_unavailable",
                        "independent_review_unavailable",
                        "invariant_review_unavailable",
                        "review_role_identity_unavailable",
                        "implementation_identity_unavailable",
                        "provider_timeout",
                    }:
                        providers_text = ""
                        if cap_payload.get("review_providers_considered"):
                            providers_text = "; ".join(
                                f"{c.get('provider')}: {c.get('reason')}"
                                for c in cap_payload["review_providers_considered"]
                            )
                        reason_msg = f"review infrastructure failure on candidate {sha[:10]}: {failure_reason}"
                        if providers_text:
                            reason_msg += f" ({providers_text})"
                        record_block(
                            self.store,
                            task_id,
                            BlockKind.EXTERNAL_DEPENDENCY,
                            reason_msg,
                            stage=str(stage),
                            candidate_sha=sha,
                            runtime=runtime_fingerprint(self.project),
                            detail={
                                "review_infrastructure_failure": failure_reason,
                                "providers_considered": cap_payload.get("review_providers_considered"),
                            },
                        )
                        return 1
                    # A failure that retrying cannot change (a missing capability or skill pack, an unauthorized provider, an invalid
                    # contract, a review workspace that cannot be built) is a real cause with a name. Left unblocked the task would idle
                    # in REVIEW with no stop reason. Incomplete or unusable reviews stay open: another reviewer attempt can succeed.
                    if str(failure_reason).startswith(_UNRECOVERABLE_REVIEW_FAILURES):
                        record_block(
                            self.store,
                            task_id,
                            BlockKind.RECOVERABLE_OPERATIONAL,
                            f"review infrastructure failure on candidate {sha[:10]}: {str(failure_reason)[:300]}",
                            stage=str(stage),
                            candidate_sha=sha,
                            runtime=runtime_fingerprint(self.project),
                            detail={"review_infrastructure_failure": str(failure_reason)[:300], "failure_code": "review_infrastructure_failure"},
                        )
                        return 1
                return 0  # unsatisfied independence with no infrastructure failure: stay in REVIEW, no remediation
            return 0
        if stage is Stage.INTEGRATE:
            if self._objective_refused(task_id, sha, "integration"):
                return 0
            if self._approval_refused(task_id, BOUNDARY_INTEGRATION, candidate_sha=sha):
                return 0  # stays in INTEGRATE with its candidate, evidence and worktree intact
            if self.adverse_policy is not None:
                bound = contract_for_candidate(self.store, task_id, sha, self.project)
                decision = adverse_gate(
                    self.store,
                    task_id,
                    sha,
                    bound.digest,
                    self.adverse_policy,
                    override=self.adverse_override,
                )
                if not decision.allowed:
                    self.last_adverse_block = decision.reasons
                    self.store.block_task(task_id)
                    record_audit(
                        self.store,
                        "adverse_review.blocked",
                        {"task_id": task_id, "reasons": list(decision.reasons)},
                    )
                    record_task_owner_state(self.store, task_id, "adverse_review_blocked", self.project)
                    return 1
            if not self._workspace_intact(task_id, sha, "INTEGRATE:before_integration", require=(EvidenceKind.VALIDATION, EvidenceKind.REVIEW)):
                return 1
            bound = contract_for_candidate(self.store, task_id, sha, self.project)
            pending = AdverseSummary(tuple(unresolved_adverse_review_findings(self.store, task_id, sha)))
            if pending:  # nothing integrates while an adverse review finding on this candidate is unresolved
                record_audit(self.store, UNRESOLVED_EVENT, {
                    "task_id": task_id, "candidate_sha": sha, "reason": pending.reason(),
                    "finding_ids": [item["finding_id"] for item in pending.findings], "stage": "INTEGRATE",
                })
                record_block(self.store, task_id, BlockKind.HUMAN_DECISION, pending.reason(), stage=str(Stage.INTEGRATE),
                             candidate_sha=sha, detail={"failure_code": "unresolved_adverse_review_finding"})
                return 1
            if not self.store.has_bound_evidence(task_id, sha, EvidenceKind.INTEGRATION, bound.digest):
                try:
                    self.integrator.integrate(self.store, task_id, sha, self.project)
                except WorkspaceMutation:
                    self._block_on_mutation(task_id, "INTEGRATE")
                    return 1
                moved = self.store.get_task(task_id)
                if moved is not None and Stage(moved["stage"]) is not Stage.INTEGRATE:
                    return 1  # the integrator rebased the candidate and sent it back to VALIDATE: earlier failures belong to the old SHA
            if not self.store.has_bound_evidence(task_id, sha, EvidenceKind.INTEGRATION, bound.digest) and self.store.has_bound_evidence(
                task_id, sha, EvidenceKind.INTEGRATION, bound.digest, EvidenceStatus.FAILED
            ):
                return self._remediate_or_block(task_id, sha, Stage.INTEGRATE)
            return self._advance_with_evidence(task_id, stage, sha, EvidenceKind.INTEGRATION, bound.digest)
        return 0

    def _workspace_intact(self, task_id: str, sha: str, stage: str, require: tuple[EvidenceKind, ...] = ()) -> bool:
        """Prove the candidate is exactly what the authorized execution sealed; on any difference record it, block the task and say no."""
        try:
            verify_candidate_workspace(self.store, self.project, task_id, sha, stage, require=require)
        except WorkspaceMutation:
            self._block_on_mutation(task_id, stage)
            return False
        return True

    def _block_on_mutation(self, task_id: str, stage: str) -> None:
        self.store.block_task(task_id)
        record_audit(self.store, "task.blocked", {"task_id": task_id, "reason": EXTERNAL_WORKSPACE_MUTATION, "stage": stage})

    def _implementation_may_still_run(self, task_id: str) -> bool:
        """True when a prior implementation process is LIVE or of UNKNOWN state; lease expiry is not proof of death."""
        from .provider_operations import recovery_problem
        if recovery_problem(self.store, task_id=task_id, project=self.project) is not None:
            return True
        for execution in self.store.running_executions():
            if execution["task_id"] != task_id or execution["kind"] != "IMPLEMENTATION":
                continue
            saved = self.store.execution_process_identity(execution["id"])
            state = classify_process(saved, process_identity(saved.pid))
            if state == "DEAD":
                self.store.mark_orphan_running_execution_failed(execution["id"], "DEAD_PROCESS_IDENTITY")
                continue
            if state == "UNKNOWN" and self.guard is not None and self.guard.recover_unknown(task_id, str(execution["id"])):
                continue  # fenced under the explicit recovery policy (never declared dead): the task continues on a replacement worktree
            return True
        return False

    def _release_unsuccessful_implementation(
        self,
        task_id: str,
        claim_id: str,
        *,
        status: str,
        reason: str,
        candidate_sha: str | None,
        durable_handoff: bool,
        provider_attempts: list | None = None,
        provider_output: str | None = None,
    ) -> None:
        from .provider_operations import recovery_problem
        if recovery_problem(self.store, task_id=task_id) is not None:
            return
        execution = self.store.latest_execution_for_claim(claim_id)
        if execution is not None and execution["status"] == ExecutionStatus.RUNNING:
            # The executor call has returned or raised, so its provider is no longer ours to wait on.
            self.store.finish_execution(execution["id"], ExecutionStatus.FAILED, result="executor_aborted")
        self.store.release_claim(claim_id)
        if self.guard is not None:
            self.guard.execution_finished(task_id)  # the owner's leftovers are not an external mutation
        record_audit(
            self.store,
            "task.implementation_cancelled" if status == "STOPPED" else "task.implementation_unsuccessful",
            {
                "task_id": task_id,
                "claim_id": claim_id,
                "execution_id": execution["id"] if execution is not None else None,
                "execution_status": execution["status"] if execution is not None else None,
                "result_status": status,
                "executor": self.executor.name,
                "reason": reason,
                "candidate_sha": candidate_sha,
                "durable_handoff": durable_handoff,
                **(
                    {"provider_output": sanitize_provider_output(provider_output)}
                    if provider_output
                    else {}
                ),
                **pool_exhaustion_evidence(reason, provider_attempts),
            },
        )

    def _diagnose(self, task_id: str, sha: str) -> Diagnosis | None:
        """Diagnose the task's failures (and, when an analyst is configured, run its separate read-only pass); never raises."""
        policy = self.diagnosis_policy
        try:
            diagnosis = diagnose(self.store, task_id, self.project, policy.repeat_threshold)
            if diagnosis is None:
                return None
            wanted = policy.dispatch == "every_failure" or (policy.dispatch == "on_repeat" and diagnosis.repeated)
            if policy.analyst is not None and wanted:
                take_call_usage()
                started = time.monotonic()
                try:
                    diagnosis.provider_analysis = policy.analyst(diagnosis, sha)
                    record_provider_call(
                        self.store, task_id=task_id, purpose="diagnosis", candidate_sha=sha, duration_seconds=time.monotonic() - started,
                        provider=str((diagnosis.provider_analysis or {}).get("provider") or "analyst"),
                        outcome="succeeded" if diagnosis.provider_analysis else "failed", reason=None if diagnosis.provider_analysis else "no usable analysis",
                        usage=take_call_usage(),
                    )
                except Exception as exc:  # noqa: BLE001 - the diagnostic pass is optional; it must never block the lifecycle
                    diagnosis.provider_analysis = None
                    record_provider_call(
                        self.store, task_id=task_id, purpose="diagnosis", provider="analyst", outcome="failed", reason=type(exc).__name__,
                        candidate_sha=sha, duration_seconds=time.monotonic() - started,
                    )
                    record_audit(self.store, "task.diagnosis_provider_failed", {"task_id": task_id, "reason": f"{type(exc).__name__}: {exc}"[:300]})
            record_audit(self.store, DIAGNOSIS_EVENT, diagnosis.audit_payload())
            return diagnosis
        except Exception as exc:  # noqa: BLE001 - diagnosis is advice; a bug in it must not change remediation behavior
            record_audit(self.store, "task.diagnosis_error", {"task_id": task_id, "reason": f"{type(exc).__name__}: {exc}"[:300]})
            return None

    def _provider_stalled(self, task_id: str) -> bool:
        """Before another implementation attempt: stop when the provider already made no progress on repeat. True means blocked."""
        if not self.diagnosis_policy.stop_on_repeat:
            return False
        try:
            diagnosis = diagnose(self.store, task_id, self.project, self.diagnosis_policy.repeat_threshold)
        except Exception:  # noqa: BLE001 - diagnosis is advice; it must not break dispatch
            return False
        if diagnosis is None or diagnosis.category != PROVIDER_NO_PROGRESS or not diagnosis.repeated:
            return False
        if not stalled_since_last_round(self.store, task_id):
            return False  # a recovery round already granted the next attempt and it has not run yet
        record_audit(self.store, DIAGNOSIS_EVENT, diagnosis.audit_payload())
        sha = diagnosis.candidate_sha or ""
        findings = self.store.open_findings_for_candidate(task_id, sha) if sha else []
        self._on_remediation_exhausted(
            task_id,
            sha,
            Stage.IMPLEMENT,
            findings,
            diagnosis,
            "repeated_failure_diagnosed",
            queue=False,
            stop_payload={**diagnosis.audit_payload(), "remediation_attempts": 0},
        )
        return self.store.get_task(task_id)["status"] == TaskStatus.BLOCKED

    def _review_satisfied(self, task_id: str, sha: str, contract_hash: str) -> bool:
        if self.adverse_policy is not None:
            return adverse_gate(self.store, task_id, sha, contract_hash, self.adverse_policy).allowed
        if unresolved_adverse_review_findings(self.store, task_id, sha):
            return False  # a PASS from another reviewer never erases an unresolved adverse finding on the same candidate
        for payload in self.store.bound_evidence_payloads(task_id, sha, EvidenceKind.REVIEW, contract_hash):
            if not self.require_independent_review or independent_review_verified(payload):
                return True
        return False

    def _integration_durable(self, task_id: str, sha: str) -> bool:
        """DONE requires the configured integration ref to actually contain the exact candidate."""
        if self.integrator.integration_ref is None:
            return True  # synthetic evidence-only integrator (no durable ref configured)
        if self.integrator.ref_contains(self.project, sha):
            # DONE only after integration is verified: expected content landed and post-merge checks passed.
            return self.guard is None or bool(self.guard.integration_verified(task_id, sha))
        record_audit(
            self.store,
            "integration.ref_missing_candidate",
            {"task_id": task_id, "candidate_sha": sha, "integration_ref": self.integrator.integration_ref},
        )
        return False

    def _advance_with_evidence(self, task_id: str, stage: Stage, sha: str, kind: EvidenceKind, contract_hash: str) -> int:
        if kind is EvidenceKind.INTEGRATION and self._objective_refused(task_id, sha, "delivery"):
            return 0
        if not self.store.has_bound_evidence(task_id, sha, kind, contract_hash, EvidenceStatus.PASSED):
            return 0
        if kind is EvidenceKind.INTEGRATION and not self._integration_durable(task_id, sha):
            return 0
        decision = evidence_allows_advance(
            current=stage,
            candidate_sha=sha,
            evidence_sha=sha,
            kind=kind,
            status=EvidenceStatus.PASSED,
        )
        self.store.advance_task(task_id, decision.target)
        record_audit(
            self.store,
            "task.advance",
            {"task_id": task_id, "stage": decision.target, "candidate_sha": sha, "reason": decision.reason},
        )
        record_task_owner_state(self.store, task_id, "task_advanced_with_evidence", self.project)
        return 1

    def _recover_integration(self, task_id: str, sha: str) -> int | None:
        """Repair a routine integration failure without the operator; None when the failure is some other kind (ordinary remediation).

        Every step is chosen by `recovery_decision.decide`: retry the same reviewed candidate, refresh it onto the current ref (a new SHA
        that is validated and independently reviewed again), redo the task on a clean worktree, or block with a typed kind.
        """
        failure = classify_integration_failure(self.store, task_id, sha)
        if failure is None:
            return None
        attempted = recoveries(self.store, task_id)
        bound = contract_for_candidate(self.store, task_id, sha, self.project)
        can_refresh = failure.category != "merge_conflict_with_current_target" and hasattr(self.integrator, "refresh")
        for _ in range(3):  # a refresh that does not apply is followed by exactly one more decision in the same tick
            ctx = build_context(
                failure,
                sha,
                attempted,
                self.max_integration_recoveries,
                relation=self._base_relation(sha),
                validation_state=self._evidence_state(task_id, sha, EvidenceKind.VALIDATION),
                review_state=self._evidence_state(task_id, sha, EvidenceKind.REVIEW),
                in_scope=lambda path: bool(_matches(path, bound.contract.allowed_files)),
                can_refresh_mechanically=can_refresh,
            )
            decision = decide(ctx, self.recovery_advisor)
            record_decision(self.store, task_id, ctx, decision)
            if decision.blocks:
                block_with_decision(self.store, task_id, sha, failure, attempted, decision, runtime_fingerprint(self.project))
                return 1
            if decision.action in {RecoveryAction.REFRESH_REVALIDATE, RecoveryAction.REFRESH_REVALIDATE_REREVIEW}:
                applied = self.integrator.refresh(self.store, task_id, sha, self.project)  # type: ignore[attr-defined]
                if not applied:  # keep the files the refresh conflicted in: scope and repeat-conflict rules need them
                    failure.files = _conflict_files(str(getattr(self.integrator, "last_refresh_failure", "") or "")) or failure.files
                record = record_recovery(self.store, task_id, sha, failure, attempted, decision.action, outcome="applied" if applied else "did_not_apply")
                if applied:
                    return 1  # a new candidate SHA is back at VALIDATE; earlier evidence belongs to the old SHA
                attempted, can_refresh = [*attempted, record], False
                continue
            record = record_recovery(self.store, task_id, sha, failure, attempted, decision.action)
            if decision.action is RecoveryAction.REPAIR_WORKTREE:
                blocked = self._redo_on_current_base(task_id, sha, failure)
                if blocked is not None:
                    refused = (
                        blocked
                        if isinstance(blocked, RecoveryDecision)
                        else RecoveryDecision(RecoveryAction.BLOCK_EXTERNAL, "rules", blocked)
                    )
                    block_with_decision(self.store, task_id, sha, failure, [*attempted, record], refused, runtime_fingerprint(self.project))
                return 1
            return 1  # RETRY_INTEGRATION (anything else an advisor could not legally say here): the next tick integrates the same candidate
        return 1

    def _base_relation(self, sha: str) -> str:
        ref = getattr(self.integrator, "integration_ref", None)
        git = GitWorkspace(self.project)
        tip = None
        if ref:
            result = git.run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
            tip = result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None
        return base_relation(lambda older, newer: git.run("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0, tip, sha)

    def _evidence_state(self, task_id: str, sha: str, kind: EvidenceKind) -> str | None:
        row = self.store.conn.execute(
            "SELECT status FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id, sha, kind)
        ).fetchone()
        return None if row is None else str(row["status"])

    def _redo_on_current_base(self, task_id: str, sha: str, failure) -> str | RecoveryDecision | None:  # type: ignore[no-untyped-def]
        """Redo the task on a clean worktree at the current integration ref; the old candidate, evidence and worktree stay as history.

        None on success, otherwise why the redo was refused.
        """
        ref = self.integrator.integration_ref or resolve_integration_ref(self.project)
        if not ref:
            return "no integration ref is configured to refresh against"
        message = (
            f"{ref} advanced after review and candidate {sha[:10]} no longer integrates ({failure.category}"
            + (f"; conflicting files: {', '.join(failure.files)}" if failure.files else "")
            + "). Redo the task on the current base and keep what already landed there."
        )
        self.store.upsert_finding(finding_identity(sha, message, None), task_id, sha, "error", message)
        self.store.advance_task(task_id, Stage.IMPLEMENT)  # a baseline cannot be moved while the task is at INTEGRATE
        try:
            old_workspace, recovery_workspace = advance_worktree_generation(self.project, task_id)
        except (GitError, OSError) as exc:
            self.store.advance_task(task_id, Stage.INTEGRATE)
            return f"cannot allocate an isolated integration-recovery worktree ({str(exc)[:200]})"
        record_audit(
            self.store,
            "integration.recovery_workspace_allocated",
            {
                "task_id": task_id,
                "candidate_sha": sha,
                "preserved_workspace": str(old_workspace),
                "recovery_workspace": str(recovery_workspace),
                "integration_ref": ref,
            },
        )
        try:
            advance_baseline(self.store, self.project, task_id, ref, reason=f"integration recovery: {failure.category}", yes=True)
        except RecoveryRefusal as exc:
            self.store.advance_task(task_id, Stage.INTEGRATE)
            if exc.code == "baseline_not_ancestor" and hasattr(self.integrator, "reconstruct_onto_current_tip"):
                applied, reason, files, code = self.integrator.reconstruct_onto_current_tip(self.store, task_id, sha, self.project)  # type: ignore[attr-defined]
                if applied:
                    record_task_owner_state(self.store, task_id, "integration_recovery_reconstructed_on_current_tip", self.project)
                    return None
                if files:
                    failure.files = files
                if code in {"ambiguous_delta", "out_of_scope_delta"}:
                    return RecoveryDecision(RecoveryAction.ABORT_UNSAFE, "rules", f"reconstructing the task-owned delta on the current {ref} was unsafe ({code}: {reason[:200]})")
                if code == "patch_conflict" or (code == "patch_failed" and failure.files):
                    conflict_files = files or failure.files
                    return RecoveryDecision(RecoveryAction.BLOCK_HUMAN_DECISION, "rules", f"reconstructing the task-owned delta on the current {ref} still conflicts in {', '.join(conflict_files) or 'the patch'}; automatic recovery cannot decide which side wins")
                return f"reconstructing the task-owned delta on the current {ref} was refused ({code}: {reason[:200]})"
            try:
                restored = restore_worktree_generation(self.project, task_id, old_workspace, recovery_workspace)
                record_audit(
                    self.store,
                    "integration.recovery_workspace_allocation_rolled_back",
                    {
                        "task_id": task_id,
                        "candidate_sha": sha,
                        "restored_workspace": str(restored),
                        "retained_recovery_workspace": str(recovery_workspace),
                        "reason": f"{exc.code}: {str(exc)[:200]}",
                    },
                )
            except (GitError, OSError) as rollback_error:
                return (
                    f"integration recovery baseline move was refused ({exc.code}: {str(exc)[:160]}) and the workspace "
                    f"generation rollback also failed ({str(rollback_error)[:160]}); both worktrees were retained"
                )
            return f"restarting on the current {ref} was refused ({exc.code}: {str(exc)[:200]})"
        record_audit(
            self.store,
            "integration.recovery_workspace_replaced",
            {
                "task_id": task_id,
                "candidate_sha": sha,
                "preserved_workspace": str(old_workspace),
                "recovery_workspace": str(recovery_workspace),
                "integration_ref": ref,
            },
        )
        record_task_owner_state(self.store, task_id, "integration_recovery_redo_on_current_base", self.project)
        return None

    def _auto_rebaseline(self, task_id: str, diagnosis: Diagnosis) -> bool:
        if diagnosis.category != STALE_BASELINE:
            return False
        integration_ref = self.integrator.integration_ref or resolve_integration_ref(self.project)
        if not integration_ref:
            return False
        try:
            rebaseline_task(
                self.store,
                self.project,
                task_id,
                integration_ref,
                validate=True,
                reason="automatic stale baseline recovery",
            )
        except RecoveryRefusal as exc:
            record_audit(
                self.store,
                "task.auto_rebaseline_refused",
                {"task_id": task_id, "code": exc.code, "message": str(exc)[:300]},
            )
            return False
        return True

    def _remediate_or_block(self, task_id: str, sha: str, failed_stage: Stage) -> int:
        if self.retained_stage == (str(failed_stage), sha):
            # The exact failed evidence is the restart hold. Ordinary execution
            # can decide remediation once its provider preflight succeeds.
            return 1
        kind = {Stage.VALIDATE: EvidenceKind.VALIDATION, Stage.REVIEW: EvidenceKind.REVIEW,
                Stage.INTEGRATE: EvidenceKind.INTEGRATION}[failed_stage]
        evidence = self.store.conn.execute(
            "SELECT status,payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? ORDER BY rowid DESC LIMIT 1",
            (task_id, sha, kind),
        ).fetchone()
        if evidence is not None:
            try:
                invalid = next((item for item in json.loads(evidence["payload"]).get("findings", [])
                                if item.get("code") == "invalid_contract"), None)
            except (TypeError, ValueError):
                invalid = None
            if invalid is not None:
                record_block(self.store, task_id, BlockKind.HUMAN_DECISION,
                    f"invalid_contract: {invalid.get('message', 'contract repair required')}; no implementation retry",
                    stage=str(failed_stage), candidate_sha=sha, detail={"failure_code": "invalid_contract"})
                return 1
        findings = self.store.open_findings_for_candidate(task_id, sha)
        if not findings:
            self.store.upsert_finding(
                f"{sha}:failed-{failed_stage}",
                task_id,
                sha,
                "error",
                f"{failed_stage} failed without structured findings",
            )
            findings = self.store.open_findings_for_candidate(task_id, sha)
        if failed_stage is Stage.REVIEW:
            routed = self._route_review_evidence(task_id, sha)
            if routed is not None:
                return routed
        if failed_stage is Stage.INTEGRATE:
            recovered = self._recover_integration(task_id, sha)
            if recovered is not None:
                return recovered
        if judgment_reason([str(f["message"]) for f in findings]) is not None:
            # A finding that says a decision is needed is not repaired by more attempts: ask the question now, not after the budget.
            return self._on_remediation_exhausted(task_id, sha, failed_stage, findings, None, "judgment_required")
        if self._targeted_workflow_repair(task_id, sha, failed_stage, evidence, findings):
            return 1
        diagnosis = self._diagnose(task_id, sha)
        if diagnosis is not None and self._auto_rebaseline(task_id, diagnosis):
            return 1
        if diagnosis is not None and diagnosis.stops_remediation and (
            diagnosis.environment_unavailable or diagnosis.diagnosis_required or diagnosis.inconclusive_validation or self.diagnosis_policy.stop_on_repeat
        ):
            # The same failure again, a proven launch outage, or a gate that never finished.
            # An unfinished gate is not a reason to implement again.
            record_audit(
                self.store,
                DIAGNOSIS_STOP_EVENT,
                {**diagnosis.audit_payload(), "remediation_attempts": self.store.task_remediation_count(task_id, str(failed_stage))},
            )
            reason = (
                "validation_environment_unavailable" if diagnosis.environment_unavailable
                else "gate_timeout_diagnosis_required" if diagnosis.diagnosis_required
                else "validation_inconclusive" if diagnosis.inconclusive_validation
                else "stale_baseline_diagnosed" if diagnosis.category == STALE_BASELINE
                else "repeated_failure_diagnosed"
            )
            return self._on_remediation_exhausted(task_id, sha, failed_stage, findings, diagnosis, reason)
        # The budget is scoped to task + failed stage so a new candidate SHA cannot reset it.
        if self.store.task_remediation_count(task_id, str(failed_stage)) >= self.remediation_policy.max_attempts:
            if diagnosis is not None and self._reopen_budget_once(task_id, failed_stage, diagnosis):
                remediation_id = self.store.add_task_remediation(task_id, str(failed_stage), sha)
                return self._queue_remediation(
                    task_id,
                    sha,
                    failed_stage,
                    findings,
                    remediation_id,
                    budget_reopened=True,
                )
            return self._on_remediation_exhausted(task_id, sha, failed_stage, findings, diagnosis, "remediation_budget_exhausted")
        remediation_id = self.store.add_task_remediation(task_id, str(failed_stage), sha)
        return self._queue_remediation(task_id, sha, failed_stage, findings, remediation_id)

    def _targeted_workflow_repair(self, task_id, sha, stage, evidence, findings) -> bool:
        if stage is not Stage.VALIDATE or evidence is None or evidence["status"] != EvidenceStatus.FAILED:
            return False
        from .provider_operations import OperationRefusal
        from .remediation import reserve_workflow_repair, workflow_proof_finding

        try:
            payload = _loads(evidence["payload"])
            finding = workflow_proof_finding(payload)
            if finding is None:
                return False
            reserve_workflow_repair(
                self.store, self.project, task_id, sha, payload, finding,
                self.remediation_policy.max_attempts,
                lambda identity: self._queue_remediation(task_id, sha, stage, findings, identity),
            )
        except OperationRefusal as exc:
            record_block(self.store, task_id, BlockKind.POLICY_SAFETY,
                f"Targeted workflow repair refused: {exc.code}; exact candidate and findings retained.",
                stage=str(stage), candidate_sha=sha,
                detail={"failure_code": exc.code, "next_owner": "engineering"})
        return True

    def _reroute_evidence_remediation(self, task_id: str) -> bool:
        latest = self.store.latest_task_remediation(task_id)
        candidate = self.store.latest_candidate(task_id)
        if candidate is not None:
            candidate_sha = str(candidate["sha"])
            if retire_unverified_browser_failure(self.store, task_id, candidate_sha):
                return True
            browser_remediation = ensure_browser_evidence_remediation(
                self.store, task_id, candidate_sha
            )
            if browser_remediation is not None:
                latest = browser_remediation
        if latest is None or candidate is None or str(latest["stage"]) != str(Stage.REVIEW):
            return False
        sha = str(candidate["sha"])
        if str(latest["candidate_sha"]) != sha:
            return False
        routed = self._route_review_evidence(task_id, sha)
        return routed is not None

    def _route_review_evidence(self, task_id: str, sha: str) -> int | None:
        requirements = review_remediations(self.store, task_id, sha)
        if not requirements or any(item.kind == CODE_CHANGE for item in requirements):
            return None
        summary = remediation_summary(requirements)
        if VALIDATION in summary:
            bound = contract_for_candidate(self.store, task_id, sha, self.project)
            if current_validation_status(self.store, self.project, task_id, sha, bound) is not EvidenceStatus.PASSED:
                self.store.advance_task(task_id, Stage.VALIDATE)
                record_audit(self.store, "task.evidence_remediation_queued", {
                    "task_id": task_id,
                    "candidate_sha": sha,
                    "from_stage": Stage.REVIEW,
                    "next_stage": Stage.VALIDATE,
                    "requirements": summary,
                })
                record_audit(self.store, "task.recheck_existing_candidate", {
                    "task_id": task_id,
                    "candidate_sha": sha,
                    "reason": "validation evidence remediation preserves the existing candidate",
                })
                return 1
            messages = summary[VALIDATION]
            self.store.advance_task(task_id, Stage.REVIEW)
            record_block(
                self.store,
                task_id,
                BlockKind.RECOVERABLE_OPERATIONAL,
                "the latest review still disputes validation evidence that the trusted current policy records as passed; "
                "implementation is not the missing work: " + "; ".join(messages[:3]),
                stage=str(Stage.REVIEW),
                candidate_sha=sha,
                runtime=runtime_fingerprint(self.project),
                detail={"failure_code": "review_validation_evidence_disagreement", "requirements": messages[:20]},
            )
            return 1
        if EXTERNAL_EVIDENCE in summary:
            messages = summary[EXTERNAL_EVIDENCE]
            self.store.advance_task(task_id, Stage.REVIEW)
            record_block(
                self.store,
                task_id,
                BlockKind.EXTERNAL_DEPENDENCY,
                "external evidence is required for the existing candidate; implementation is not the missing work: "
                + "; ".join(messages[:3]),
                stage=str(Stage.REVIEW),
                candidate_sha=sha,
                runtime=runtime_fingerprint(self.project),
                detail={"failure_code": "external_evidence_required", "requirements": messages[:20]},
            )
            record_audit(self.store, "task.evidence_remediation_blocked", {
                "task_id": task_id,
                "candidate_sha": sha,
                "requirements": summary,
            })
            return 1
        if HUMAN_DECISION in summary:
            messages = summary[HUMAN_DECISION]
            self.store.advance_task(task_id, Stage.REVIEW)
            record_block(
                self.store,
                task_id,
                BlockKind.HUMAN_DECISION,
                "a human decision is required for the existing candidate; implementation cannot supply it: "
                + "; ".join(messages[:3]),
                stage=str(Stage.REVIEW),
                candidate_sha=sha,
                runtime=runtime_fingerprint(self.project),
                detail={"failure_code": "human_decision_required", "requirements": messages[:20]},
            )
            return 1
        return None

    def _queue_remediation(
        self,
        task_id: str,
        sha: str,
        failed_stage: Stage,
        findings: list,
        remediation_id: str | None = None,
        **extra: Any,
    ) -> int:
        remediation = self.store.task_remediation(remediation_id) if remediation_id is not None else None
        if remediation_id is not None and remediation is None:
            raise RuntimeError(f"remediation ledger row disappeared: {remediation_id}")
        for finding in findings:
            self.remediation_policy.record_attempt(
                self.store,
                str(finding["id"]),
                "QUEUED",
                {
                    "candidate_sha": sha,
                    "failed_stage": failed_stage,
                    "next_stage": Stage.IMPLEMENT,
                },
            )
        self.store.advance_task(task_id, Stage.IMPLEMENT)
        ledger_payload = (
            {
                "remediation_id": remediation_id,
                "budget_epoch": int(remediation["budget_epoch"]),
            }
            if remediation is not None
            else {}
        )
        retry_event_id = record_audit(
            self.store,
            "task.remediation_queued",
            {
                "task_id": task_id,
                "candidate_sha": sha,
                "stage": failed_stage,
                "finding_count": len(findings),
                **ledger_payload,
                **extra,
            },
        )
        if remediation_id is not None:
            self.store.bind_task_remediation_retry(remediation_id, retry_event_id)
        record_task_owner_state(self.store, task_id, "remediation_queued", self.project)
        return 1

    def _reopen_budget_once(self, task_id: str, failed_stage: Stage, diagnosis: Diagnosis) -> bool:
        if diagnosis.category in {CONTRACT_SCOPE, STALE_BASELINE, VALIDATION_GATE}:
            return False  # more code cannot fix an immutable scope or an unavailable validation environment
        signature = {"stage": str(failed_stage), "category": diagnosis.category, "summary": normalize(diagnosis.summary[:300])}
        for row in self.store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type=? ORDER BY created_at DESC, rowid DESC",
            ("task.parent_budget_reopened",),
        ):
            payload = _loads(row["payload"])
            previous = payload.get("signature")
            if isinstance(previous, dict):
                previous = {**previous, "summary": normalize(str(previous.get("summary", "")))}
            previous_stage = payload.get("stage")
            if previous_stage is None and isinstance(previous, dict):
                previous_stage = previous.get("stage")
            # One reopening is the task/stage boundary. A diagnosis whose repeat
            # wording changes after the first epoch must not manufacture another.
            if payload.get("task_id") == task_id and previous_stage == str(failed_stage):
                return False
        cleared = self.store.clear_task_remediations(task_id, str(failed_stage))
        record_audit(
            self.store,
            "task.parent_budget_reopened",
            {
                "task_id": task_id,
                "stage": str(failed_stage),
                "reason": "budget_is_safety_not_completion",
                "signature": signature,
                "cleared": cleared,
            },
        )
        record_task_owner_state(self.store, task_id, "parent_budget_reopened", self.project)
        return True

    def _implementation_health(self, task_id: str) -> dict[str, str]:
        """provider -> "ok" or the reason it cannot take the next implementation attempt (empty when there is no provider pool)."""
        pool = getattr(self.executor, "pool", None)
        if pool is None:
            return {}
        try:
            return {v.provider: ("ok" if v.eligible else v.reason) for v in pool.evaluate(self.store, "IMPLEMENT", task_id)}
        except Exception:  # noqa: BLE001 - health is an input to a decision, never a reason to fail the lifecycle
            return {}

    def _on_remediation_exhausted(
        self,
        task_id: str,
        sha: str,
        failed_stage: Stage,
        findings: list,
        diagnosis: Diagnosis | None,
        cause: str,
        *,
        queue: bool = True,
        stop_payload: dict[str, Any] | None = None,
    ) -> int:
        """The remediation budget (or an identical repeat) ended the ordinary attempts. Recover with a different approach, or block with
        the kind of block it really is; budget exhaustion alone is never a question for the operator."""
        done = rounds(self.store, task_id)
        messages = [str(f["message"]) for f in findings]
        needs_judgment = judgment_reason(messages)
        if needs_judgment is None and diagnosis is not None and diagnosis.category == CONTRACT_SCOPE:
            needs_judgment = "the contract's allowed files and the work disagree: should the contract be widened (stagemesh rebind-contract) to include what the work needed, or must the work stay inside it?"
        health = self._implementation_health(task_id)
        if needs_judgment is not None:
            category = JUDGMENT_REQUIRED
        elif diagnosis is not None and diagnosis.inconclusive_validation:
            category = INCONCLUSIVE_VALIDATION
        elif diagnosis is not None and diagnosis.category in {STALE_BASELINE, VALIDATION_GATE}:
            category = ENVIRONMENT_BLOCKED  # no provider attempt can fix a baseline that cannot advance or a gate that cannot run
        else:
            category = REMEDIATION_EXHAUSTED
        ctx = RecoveryContext(
            stage=str(failed_stage),
            failure_category=category,
            candidate_sha=sha,
            validation_state=self._evidence_state(task_id, sha, EvidenceKind.VALIDATION),
            review_state=self._evidence_state(task_id, sha, EvidenceKind.REVIEW),
            retry_history=tuple(RecoveryAttempt(str(r.get("action")), REMEDIATION_EXHAUSTED) for r in done),
            provider_health=health,
            recovery_attempts=len(done),
            max_attempts=MAX_EXHAUSTION_ROUNDS,
        )
        decision = decide(ctx, self.recovery_advisor)
        if decision.blocks and stop_payload is not None:
            record_audit(self.store, DIAGNOSIS_STOP_EVENT, stop_payload)
        record_decision(self.store, task_id, ctx, decision)
        tried = [str(r.get("action")) for r in done]
        if decision.blocks:
            reason = needs_judgment if decision.action is RecoveryAction.BLOCK_HUMAN_DECISION and needs_judgment else decision.reason
            record_audit(
                self.store,
                "task.remediation_exhausted",
                {
                    "task_id": task_id,
                    "candidate_sha": sha,
                    "stage": failed_stage,
                    "reason": cause,
                    "block_kind": block_kind_for(decision).value,
                    "why_automatic_recovery_stopped": reason,
                    "recoveries_attempted": tried,
                },
            )
            record_block(
                self.store,
                task_id,
                block_kind_for(decision),
                f"{failed_stage} failed on {sha[:10]} ({cause}): {reason}",
                stage=str(failed_stage),
                candidate_sha=sha,
                runtime=runtime_fingerprint(self.project),
                detail={"recoveries_attempted": tried, "open_findings": len(findings)},
            )
            return 1
        record_audit(
            self.store,
            ROUND_EVENT,
            {"task_id": task_id, "candidate_sha": sha, "stage": failed_stage, "action": decision.action.value, "cause": cause, "round": len(done) + 1},
        )
        if decision.action is RecoveryAction.SWITCH_PROVIDER:
            record_audit(self.store, SWITCH_EVENT, {"task_id": task_id, "avoid": producers_of_failed_candidates(self.store, task_id)})
        if not queue:
            return 1  # the task is about to be dispatched again: the switch / clean worktree applies to that attempt
        return self._queue_remediation(task_id, sha, failed_stage, findings, recovery_round=len(done) + 1, recovery_action=decision.action.value)


def _loads(raw: object) -> dict[str, Any]:
    try:
        value = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}
