"""The deterministic development supervisor.

`Supervisor` observes durable state and git, applies the pure policies in this package, performs only non-destructive actions
(create-only refs, replacement candidates, preserved snapshots) and records every decision in the audit-log trace. LLMs may implement,
review and help diagnose; none of the decisions made here consult one.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from pathlib import Path

from ..audit import record_audit
from ..baseline import resolve_integration_ref
from ..contract_binding import contract_for_candidate
from ..domain import EvidenceKind, EvidenceStatus, ExecutionKind, ExecutionStatus, Stage
from ..execution_ownership import (
    execution_tree_unresolved,
    tree_description,
    validation_tree_unresolved,
)
from ..git import GitError
from ..objective_delivery import objective_delivery_problem
from ..persistence import Store
from ..process_identity import classify_process, owner_execution_fields, process_identity
from ..review import independent_review_verified
from ..serialized_integration import REBASED_EVENT
from ..workspace_guard import record_supervised_move
from ..workspaces import _WORKTREE_CREATION, _task_key, advance_worktree_generation, task_workspace
from . import base_state as base
from .ci_diagnosis import (
    CIClass,
    CIDiagnosis,
    Conclusion,
    HostedCI,
    TestObservation,
    diagnose_ci,
    observations_from_log,
    plan_ci_response,
    unresolved_ci_escalation,
)
from .decisions import (
    DECISION_EVENT,
    OUTCOME_EVENT,
    Action,
    AutonomyDecision,
    Condition,
    Escalation,
    EscalationReason,
    TaskOutcome,
    decision_trace,
    record_decision,
    record_task_outcome,
    trace_marker,
)
from .dependencies import (
    DependencyAssessment,
    MergeOutcome,
    PRDependency,
    PRState,
    PullRequest,
    PullRequestAdapter,
    evaluate_dependencies,
    load_pull_requests,
)
from .destructive_git import execute_preserved_cleanup
from .gitfacts import GitFacts
from .github_adapter import (
    GitHubAdapterError,
    GitHubAuthorizationError,
    GitHubRateLimited,
    authorization_escalation,
)
from .merge_policy import (
    IntegrationPolicy,
    MergeFacts,
    MergeVerdict,
    PostMergeCheck,
    PostMergeVerdict,
    verify_integration,
)
from .provenance import (
    CandidateProvenance,
    Mutation,
    WorkspaceOwnership,
    check_ownership,
    claim_workspace,
    load_ownership,
    load_provenance,
    record_lineage,
    revoke_evidence,
    save_ownership,
    tracked_fingerprint,
)
from .recovery_policy import (
    GitOperationRequest,
    RecoveryPolicy,
    decide_execution_recovery,
    decide_git_operation,
)
from .review_policy import ReviewAssessment, ReviewReport, assess_review, severity_blocks
from .scope import DeferredItem, TaskScope, deferred_items, record_deferred

POLICY = "supervisor/v1"
DEPENDENCY_EVENT = "autonomy.pr_dependency"
INTEGRATED_EVENT = "autonomy.integrated"
CI_RERUN_EVENT = "autonomy.ci_rerun_requested"


class ExternalWorkspaceMutation(RuntimeError):
    """Raised when an execution-owned worktree was changed by something other than its owner. Typed: never adopted."""

    code = "EXTERNAL_WORKSPACE_MUTATION"

    def __init__(self, decision: AutonomyDecision):
        self.decision = decision
        super().__init__(f"{self.code}: {decision.trace_line()}")


class Supervisor:
    def __init__(
        self,
        store: Store,
        project: Path,
        *,
        integration_ref: str | None = None,
        hosted_ci: HostedCI | None = None,
        pull_requests: PullRequestAdapter | None = None,
        integration_policy: IntegrationPolicy | None = None,
        recovery_policy: RecoveryPolicy | None = None,
        max_reconstructs: int = 1,
        max_remediations: int = 3,
        post_merge_checks: Sequence[Callable[[], PostMergeCheck]] = (),
    ):
        self.store = store
        self.project = Path(project).resolve()
        self.facts = GitFacts(self.project)
        self.integration_ref = integration_ref or resolve_integration_ref(self.project) or "HEAD"
        self.hosted_ci = hosted_ci
        self.pull_requests = pull_requests
        self.integration_policy = integration_policy or IntegrationPolicy()
        self.recovery_policy = recovery_policy or RecoveryPolicy()
        self.max_reconstructs = max_reconstructs
        self.max_remediations = max_remediations
        self.post_merge_checks = tuple(post_merge_checks)
        self.last_ci_diagnosis: CIDiagnosis | None = None  # structured companion of the last assess_ci decision

    # --- trace ----------------------------------------------------------------------------------------------------------------

    def record(self, decision: AutonomyDecision) -> AutonomyDecision:
        """Write the decision to the durable trace unless it is identical to the task's most recent one."""
        if decision.task_id is not None:
            last = self.store.conn.execute(
                "SELECT payload FROM audit_events WHERE event_type=? AND json_extract(payload, '$.task_id')=? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (DECISION_EVENT, decision.task_id),
            ).fetchone()
            if last is not None and json.loads(last["payload"]).get("trace") == decision.trace_line():
                return decision
        record_decision(self.store, decision)
        return decision

    def trace(self, task_id: str | None = None) -> list[dict[str, object]]:
        return decision_trace(self.store, task_id)

    def trace_marker(self) -> int:
        return trace_marker(self.store)

    def trace_after(self, task_id: str, marker: int) -> list[dict[str, object]]:
        """Exactly this task's decisions made after `marker`, however many other decisions were recorded meanwhile."""
        return decision_trace(self.store, task_id, limit=10000, after_rowid=marker)

    # --- capability 1: candidate integrity --------------------------------------------------------------------------------------

    def provenance(self, task_id: str) -> CandidateProvenance:
        return load_provenance(self.store, task_id)

    # --- capability 2: external workspace mutation --------------------------------------------------------------------------------

    def claim_workspace(self, task_id: str, worktree: Path, **kwargs: object) -> WorkspaceOwnership:
        return claim_workspace(self.store, task_id, Path(worktree), **kwargs)  # type: ignore[arg-type]

    def check_workspace(
        self, task_id: str, *, fetch: bool = False, execution_running: bool | None = None, restore: bool | None = None
    ) -> AutonomyDecision | None:
        """None when the workspace is as StageMesh left it; otherwise a recorded EXTERNAL_WORKSPACE_MUTATION decision.

        `execution_running` means the owner may legitimately be editing tracked files. `restore` (default: only when no execution is
        running) resets the owned worktree to what was recorded after the foreign state has been preserved under a quarantine ref.
        """
        ownership = load_ownership(self.store, task_id)
        if ownership is None:
            return None
        running = self._execution_running(task_id) if execution_running is None else execution_running
        candidate = self.store.latest_candidate(task_id)
        check = check_ownership(
            ownership,
            fetch=fetch,
            # The worktree must match the latest candidate only while that candidate is pending (validate/review/integrate); at IMPLEMENT
            # (a remediation or reconstruct under way) a new attempt legitimately starts from somewhere else.
            recorded_candidate=str(candidate["sha"]) if candidate is not None and self._candidate_pending(task_id) else None,
            execution_running=running,
        )
        if check.clean:
            if check.adopted_owner_advance:  # only commits by StageMesh/the owning provider were added
                save_ownership(
                    self.store,
                    replace(
                        ownership,
                        expected_head=check.adopted_owner_advance,
                        tracked_fingerprint=tracked_fingerprint(Path(ownership.worktree)),
                    ),
                )
            return None
        if self._restore_pending_candidate(task_id, ownership, check.mutations, candidate):
            return None
        return self.record(self._quarantine(task_id, ownership, check.mutations, (not running) if restore is None else restore))

    def _restore_pending_candidate(
        self, task_id: str, ownership: WorkspaceOwnership, mutations: list[Mutation], candidate: object | None
    ) -> bool:
        """Repair a pending candidate worktree that was restored to its pre-candidate head after an interrupted handoff."""
        if candidate is None or not self._candidate_pending(task_id):
            return False
        if len(mutations) != 1 or mutations[0].kind != "CANDIDATE_PROVENANCE_MISMATCH":
            return False
        sha = str(candidate["sha"])
        worktree = Path(ownership.worktree)
        if mutations[0].expected != sha or mutations[0].observed != ownership.expected_head:
            return False
        if not (worktree / ".git").exists():
            return False
        facts = GitFacts(worktree)
        if not (
            facts.exists(sha)
            and facts.exists(ownership.expected_head)
            and facts.is_ancestor(ownership.expected_head, sha)
        ):
            return False
        if tracked_fingerprint(worktree) != ownership.tracked_fingerprint:
            return False
        facts.git.run("checkout", "-q", "--detach", sha)
        if not record_supervised_move(self.project, task_id, ownership.expected_head, sha, sha) and not record_supervised_move(
            self.project, task_id, sha, sha, sha
        ):
            return False
        save_ownership(self.store, replace(ownership, expected_head=sha, tracked_fingerprint=tracked_fingerprint(worktree)))
        record_audit(
            self.store,
            "candidate.ownership_reconciled",
            {"task_id": task_id, "candidate_sha": sha, "previous_head": ownership.expected_head, "worktree": str(worktree)},
        )
        return True

    def execution_finished(self, task_id: str) -> None:
        """An owned execution ended (successfully or not): what it left in the worktree is the owner's, not a second writer's.

        HEAD and ref movement by anyone else is still detected first (and recorded; the restore happens at the next hand-over);
        only then are the owner's uncommitted tracked edits adopted as the new expectation.
        """
        try:
            if self.check_workspace(task_id, execution_running=True, restore=False) is not None:
                return
            ownership = load_ownership(self.store, task_id)
            if ownership is not None and (Path(ownership.worktree) / ".git").exists():
                save_ownership(self.store, replace(ownership, tracked_fingerprint=tracked_fingerprint(Path(ownership.worktree))))
        except GitError:
            return  # unobservable: the next hand-over will fail closed

    def candidate_committed(self, task_id: str, sha: str) -> None:
        """StageMesh itself committed `sha` in the task worktree: register it as the expected HEAD. Trust is by registration, never by a
        committer identity the worktree declares for itself. Ignored unless the worktree really is at `sha`."""
        ownership = load_ownership(self.store, task_id)
        if ownership is None:
            return
        worktree = Path(ownership.worktree)
        if not (worktree / ".git").exists() or GitFacts(worktree).resolve("HEAD") != sha:
            return
        record_supervised_move(self.project, task_id, ownership.expected_head, sha, sha)
        save_ownership(self.store, replace(ownership, expected_head=sha, tracked_fingerprint=tracked_fingerprint(worktree)))

    def candidate_pending(self, task_id: str) -> bool:
        return self._candidate_pending(task_id)

    def _candidate_pending(self, task_id: str) -> bool:
        task = self.store.get_task(task_id)
        return task is not None and str(task["stage"]) in {"VALIDATE", "REVIEW", "INTEGRATE"}

    def require_clean_workspace(self, task_id: str, *, fetch: bool = False) -> None:
        decision = self.check_workspace(task_id, fetch=fetch)
        if decision is not None:
            raise ExternalWorkspaceMutation(decision)

    def _quarantine(self, task_id: str, ownership: WorkspaceOwnership, mutations: list[Mutation], restore: bool) -> AutonomyDecision:
        """Preserve what the other writer left, restore the owned workspace to what was recorded, adopt nothing."""
        key = _task_key(task_id)
        worktree = Path(ownership.worktree)
        refs: dict[str, str] = {}
        restored = False
        replacement_branch: str | None = None
        local = [m for m in mutations if m.kind in {"HEAD_MOVED", "HEAD_REWRITTEN", "TRACKED_FILES_MODIFIED", "CANDIDATE_PROVENANCE_MISMATCH"}]
        for mutation in mutations:
            if mutation.kind in {"CANDIDATE_REF_MOVED", "REMOTE_REF_MOVED"} and self.facts.exists(mutation.observed):
                ref = f"refs/stagemesh/quarantine/{key}/{mutation.observed[:12]}"
                self.facts.ensure_ref(ref, mutation.observed)
                refs[mutation.kind] = ref
        if local and (worktree / ".git").exists():
            snapshot = GitFacts(worktree).snapshot_worktree(worktree, f"StageMesh quarantine of {task_id}: preserved external mutation")
            if snapshot:
                ref = f"refs/stagemesh/quarantine/{key}/{snapshot[:12]}"
                self.facts.ensure_ref(ref, snapshot)
                refs["worktree_snapshot"] = ref
            if restore:  # never reset a worktree an execution may still be writing to
                work = GitFacts(worktree)
                restored = self._destructive_cleanup(
                    task_id,
                    work,
                    ownership.expected_head,
                    "restore the quarantined worktree to its recorded owned state",
                    snapshot=snapshot,
                )
        for mutation in mutations:
            if mutation.kind == "CANDIDATE_REF_MOVED" and ownership.candidate_ref and ownership.expected_ref_tip and restore:
                moved = self.facts.git.run("update-ref", ownership.candidate_ref, ownership.expected_ref_tip, mutation.observed, check=False)
                restored = restored or moved.returncode == 0
        candidate = self.store.latest_candidate(task_id)
        if any(m.kind == "REMOTE_REF_MOVED" for m in mutations) and candidate is not None:
            branch = (ownership.remote_branch or "candidate").replace("/", "-")
            replacement_branch = f"refs/heads/{branch}-sm-{str(candidate['sha'])[:7]}"
            self.facts.ensure_ref(replacement_branch, str(candidate["sha"]))
            refs["replacement_branch"] = replacement_branch
        tainted = self._candidate_tainted(ownership)
        recovery: str | None = None
        if tainted and candidate is not None:
            revoke_evidence(self.store, task_id, str(candidate["sha"]), "candidate contains commits StageMesh did not make")
            recovery = self._rebuild_from_baseline(task_id, ownership, str(candidate["sha"]), restore)
        first = mutations[0]
        foreign = sorted({sha for m in mutations for sha in m.foreign_commits})
        head_now = GitFacts(worktree).resolve("HEAD") if (worktree / ".git").exists() else None
        return AutonomyDecision(
            Condition.EXTERNAL_WORKSPACE_MUTATION,
            POLICY,
            Action.FAIL_CLOSED_QUARANTINE,
            task_id,
            {"mutation": ",".join(sorted({m.kind for m in mutations})), "workspace": ownership.worktree},
            {
                "expected_head": ownership.expected_head,
                **({"observed_head": first.observed} if first.kind.startswith("HEAD") else {}),
                **({"foreign_commit": foreign[0]} if foreign else {}),
            },
            {
                "mutations": [m.to_dict() for m in mutations],
                "adopted": False,
                "quarantine_refs": refs,
                "workspace_restored_to_recorded_head": restored,
                "head_after": head_now,
                "candidate_tainted": tainted,
                "recovery": recovery,
                "evidence_for_mutated_state_authorizes_integration": False,
                "published_replacement_required": replacement_branch is not None,
            },
        )

    def _rebuild_from_baseline(self, task_id: str, ownership: WorkspaceOwnership, candidate: str, restore: bool) -> str | None:
        """A tainted candidate can never be integrated and revalidating the same SHA cannot help: rebuild the work from the baseline."""
        from ..remediation import finding_identity

        baseline = self.store.task_baseline(task_id)
        self.facts.ensure_ref(f"refs/stagemesh/preserved/{_task_key(task_id)}/{candidate[:12]}", candidate)  # nothing is lost
        worktree = Path(ownership.worktree)
        if not restore or baseline is None or not (worktree / ".git").exists():
            return None  # an execution may be writing there: the next hand-over performs the rebuild
        work = GitFacts(worktree)
        if not self._destructive_cleanup(
            task_id,
            work,
            baseline,
            "discard the tainted candidate only after preserving it and the worktree state",
        ):
            return None
        message = f"candidate {candidate[:7]} contained commits StageMesh did not make; rebuild the objective from the baseline {baseline[:7]}"
        self.store.upsert_finding(finding_identity(candidate, message), task_id, candidate, "error", message)
        self.store.add_task_remediation(task_id, "INTEGRATE", candidate)
        self.store.advance_task(task_id, Stage.IMPLEMENT)
        save_ownership(self.store, replace(ownership, expected_head=baseline, tracked_fingerprint=tracked_fingerprint(worktree)))
        return "REBUILD_FROM_BASELINE"

    def content_already_landed(self, candidate_sha: str) -> bool:
        """True when a recorded decision found every change of this candidate already on the base, and the base still has that content."""
        rows = self.store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type=? AND json_extract(payload, '$.shas.candidate')=? ORDER BY created_at DESC, rowid DESC",
            (DECISION_EVENT, candidate_sha),
        ).fetchall()
        if not any(json.loads(row["payload"]).get("detail", {}).get("content_already_on_base") for row in rows):
            return False
        task = self.store.conn.execute("SELECT task_id FROM candidates WHERE sha=? LIMIT 1", (candidate_sha,)).fetchone()
        binding = self.store.contract_binding(str(task["task_id"]), candidate_sha) if task is not None else None
        baseline = str(binding["baseline_sha"]) if binding is not None and binding["baseline_sha"] else None
        tip = self.facts.resolve(self.integration_ref)
        if baseline is None or tip is None:
            return False
        return all(self.facts.blob_at(candidate_sha, path) == self.facts.blob_at(tip, path) for path in self.facts.changed_paths(baseline, candidate_sha))

    def _candidate_tainted(self, ownership: WorkspaceOwnership) -> bool:
        """True when the latest candidate's own range contains a commit that is neither registered with StageMesh nor by a trusted provider."""
        candidate = self.store.latest_candidate(ownership.task_id)
        baseline = self.store.task_baseline(ownership.task_id)
        if candidate is None or baseline is None or not self.facts.exists(str(candidate["sha"])) or not self.facts.exists(baseline):
            return False
        if not self.facts.is_ancestor(baseline, str(candidate["sha"])):
            return False
        trusted = {e.casefold() for e in ownership.trusted_committer_emails}
        registered = {str(row["sha"]) for row in self.store.conn.execute("SELECT sha FROM candidates WHERE task_id=?", (ownership.task_id,))}
        return any(
            sha not in registered and self.facts.commit(sha).committer_email.casefold() not in trusted
            for sha in self.facts.commits_between(baseline, str(candidate["sha"]))
        )

    def _execution_running(self, task_id: str) -> bool:
        return any(row["task_id"] == task_id for row in self.store.running_executions())

    # --- capabilities 3 and 4: base advancement and history rewrite -----------------------------------------------------------------

    def reconcile_base(self, task_id: str, *, new_base_ref: str | None = None, dependency_landed: bool = False) -> AutonomyDecision | None:
        """Observe the integration base, classify it, and act: refresh, retarget, reconstruct or escalate.

        Never rewrites the original candidate. Replacement candidates are new SHAs with provenance; the task returns to VALIDATE so
        validation and independent review are rerun on the exact replacement.
        """
        candidate_row = self.store.latest_candidate(task_id)
        if candidate_row is None or not self._candidate_pending(task_id):
            return None  # nothing is awaiting integration (a remediation or reconstruct is in flight): there is nothing to decide again
        candidate = str(candidate_row["sha"])
        binding = self.store.contract_binding(task_id, candidate)
        old_base = str(binding["baseline_sha"]) if binding is not None and binding["baseline_sha"] else self.store.task_baseline(task_id)
        new_base = self.facts.resolve(new_base_ref or self.integration_ref)
        state = base.classify_base(self.facts, candidate=candidate, old_base=old_base, new_base=new_base, dependency_landed=dependency_landed)
        left = max(0, self.max_reconstructs - self._reconstruct_count(task_id))
        plan = base.plan_base_response(state, task_id=task_id, reconstruct_attempts_left=left)
        if plan is None:
            return None
        if plan.action in {Action.PROCEED, Action.ESCALATE_TO_FOUNDER}:
            return self.record(plan)
        assert old_base is not None and new_base is not None
        key = _task_key(task_id)
        result = base.build_replacement_candidate(
            self.facts, task_key=key, candidate=candidate, old_base=old_base, new_base=new_base, reason=state.condition.value
        )
        if result.already_on_base:  # the same change landed independently: nothing to refresh and nothing to ask anybody
            return self.record(
                AutonomyDecision(
                    Condition.CANDIDATE_ALREADY_INTEGRATED,
                    base.POLICY,
                    Action.PROCEED,
                    task_id,
                    state.observed(),
                    {"candidate": candidate},
                    {"content_already_on_base": True, "dropped_commits": list(result.dropped_commits)},
                )
            )
        proof_ok = result.ok and result.proof is not None and result.proof.proven  # the proof is required in every case
        if not result.ok or not proof_ok:
            if result.ok and result.proof is not None:
                result.reason = "equivalence could not be proven for the transplanted candidate"
                result.conflicts = ("<equivalence unproven>",)
            decision = base.conflict_decision(state, result, task_id=task_id, reconstruct_attempts_left=left)
            if decision.action is Action.RECONSTRUCT_ON_NEW_BASE:
                self._apply_reconstruct(task_id, candidate, new_base, result)
            return self.record(decision)
        replacement = str(result.replacement)
        producer = str(candidate_row["produced_by"])
        bound = contract_for_candidate(self.store, task_id, candidate, self.project)
        self.store.add_candidate(task_id, replacement, producer, durable_handoff=True)
        self.store.bind_contract(task_id, replacement, new_base, bound.version, bound.digest, bound.canonical_json)
        self.store.advance_task(task_id, Stage.VALIDATE)
        record_lineage(
            self.store,
            task_id,
            candidate,
            replacement,
            state.condition.value,
            old_base=old_base,
            new_base=new_base,
            preserved_ref=result.preserved_ref,
            replacement_ref=result.replacement_ref,
        )
        record_audit(  # keeps the existing rebase budget (SerializedIntegrator) accurate
            self.store,
            REBASED_EVENT,
            {"task_id": task_id, "from_candidate": candidate, "candidate_sha": replacement, "onto": new_base, "ref": self.integration_ref},
        )
        self._rebind_ownership(task_id, replacement)
        rewritten = state.condition is not Condition.BASE_ADVANCED
        action = Action.CREATE_RETARGETED_CANDIDATE if rewritten else Action.REFRESH_CANDIDATE
        observed = state.observed()
        decision = AutonomyDecision(
            state.condition,
            base.POLICY,
            action,
            task_id,
            observed,
            {"original_candidate": candidate, "replacement_candidate": replacement},
            {
                "proof": result.proof.to_dict() if result.proof else None,
                "preserved_original_ref": result.preserved_ref,
                "replacement_ref": result.replacement_ref,
                "transplanted_commits": list(result.transplanted),
                "dropped_commits": list(result.dropped_commits),
                "evidence_invalidated": ["VALIDATION", "REVIEW"],
                "task_stage_after": "VALIDATE",
                "original_candidate_rewritten": False,
                "force_push": False,
            },
        )
        return self.record(decision)

    def _reconstruct_count(self, task_id: str) -> int:
        return sum(1 for d in decision_trace(self.store, task_id) if d.get("action") == Action.RECONSTRUCT_ON_NEW_BASE.value)

    def _apply_reconstruct(self, task_id: str, candidate: str, new_base: str, result: base.RetargetResult) -> None:
        """Fresh implementation attempt on the new base; the conflicting original is preserved and described to the agent."""
        self.facts.ensure_ref(f"refs/stagemesh/preserved/{_task_key(task_id)}/{candidate[:12]}", candidate)
        message = (
            f"candidate {candidate[:7]} conflicts with base {new_base[:7]}"
            + (f" in {', '.join(result.conflicts[:5])}" if result.conflicts else "")
            + "; re-implement the objective on the current base"
        )
        from ..remediation import finding_identity

        self.store.upsert_finding(finding_identity(candidate, message), task_id, candidate, "error", message)
        self.store.add_task_remediation(task_id, "INTEGRATE", candidate)
        self.store.rebaseline_task(task_id, new_base, None)
        self.store.advance_task(task_id, Stage.IMPLEMENT)
        self._reset_idle_worktree(task_id, new_base)  # the fresh attempt must start from the new base, not on top of the old candidate

    def _reset_idle_worktree(self, task_id: str, target: str) -> None:
        """Put the task's idle worktree exactly on `target` (the old state is preserved in refs by the callers) and register the move."""
        ownership = load_ownership(self.store, task_id)
        if ownership is None or self._execution_running(task_id):
            return
        worktree = Path(ownership.worktree)
        if not (worktree / ".git").exists():
            return
        work = GitFacts(worktree)
        snapshot = work.snapshot_worktree(worktree, f"StageMesh: state of {task_id}'s worktree before it was reset onto {target[:7]}")
        if snapshot:  # preserved first: a reset never destroys anything nobody recorded
            self.facts.ensure_ref(f"refs/stagemesh/quarantine/{_task_key(task_id)}/{snapshot[:12]}", snapshot)
        if not self._destructive_cleanup(
            task_id,
            work,
            target,
            "move an idle task worktree to the replacement candidate after preserving its prior state",
            snapshot=snapshot,
        ):
            return
        if work.resolve("HEAD") == target:
            previous = ownership.expected_head
            latest = self.store.latest_candidate(task_id)
            if record_supervised_move(
                self.project, task_id, previous, target, None if latest is None else str(latest["sha"]), require_same_dirty=False
            ):
                save_ownership(self.store, replace(ownership, expected_head=target, tracked_fingerprint=tracked_fingerprint(worktree)))

    def _rebind_ownership(self, task_id: str, replacement: str) -> None:
        """After a refresh, move the task's idle worktree onto the replacement so the guard sees StageMesh's own change, not a mutation.

        Only a worktree with no running execution and no uncommitted tracked changes is moved; anything else is left exactly as it is
        (and the recorded expectation is not changed), because moving it could destroy work.
        """
        ownership = load_ownership(self.store, task_id)
        if ownership is None:
            return
        worktree = Path(ownership.worktree)
        if self._execution_running(task_id) or not (worktree / ".git").exists():
            return
        work = GitFacts(worktree)
        if tracked_fingerprint(worktree) != ownership.tracked_fingerprint:
            return  # anything that is not what was recorded (tracked edits, a new untracked file) is never adopted by a refresh
        if work.git.run("checkout", "--detach", "--quiet", replacement, check=False).returncode != 0:
            return
        previous = ownership.expected_head
        if not record_supervised_move(self.project, task_id, previous, replacement, replacement):
            work.git.run("checkout", "--detach", "--quiet", previous, check=False)
            return
        save_ownership(self.store, replace(ownership, expected_head=replacement, tracked_fingerprint=tracked_fingerprint(worktree)))

    # --- capability 5: PR dependencies ---------------------------------------------------------------------------------------------

    def declare_dependency(self, task_id: str, pr: int, depends_on: int) -> None:
        record_audit(self.store, DEPENDENCY_EVENT, {"task_id": task_id, "pr": pr, "depends_on": depends_on})

    def declared_dependencies(self) -> list[PRDependency]:
        seen: dict[tuple[int, int], PRDependency] = {}
        for row in self.store.conn.execute("SELECT payload FROM audit_events WHERE event_type=? ORDER BY created_at, rowid", (DEPENDENCY_EVENT,)):
            payload = json.loads(row["payload"])
            seen[(int(payload["pr"]), int(payload["depends_on"]))] = PRDependency(int(payload["pr"]), int(payload["depends_on"]))
        return list(seen.values())

    def assess_dependencies(self, task_id: str, pr_number: int, *, apply: bool = True) -> DependencyAssessment:
        """Evaluate the PR's dependencies. When all have landed, retarget its base and refresh the candidate: it resumes by itself."""
        if self.pull_requests is None:
            raise RuntimeError("a PullRequestAdapter is required to assess PR dependencies")
        edges = self.declared_dependencies()
        numbers = {pr_number, *(e.depends_on for e in edges), *(e.pr for e in edges)}
        prs = load_pull_requests(self.pull_requests, sorted(numbers))
        self._discover_stack_parents(pr_number, prs)
        previous = [d for d in decision_trace(self.store, task_id) if d.get("condition", "").startswith("DEPENDENCY_") or d.get("action") == Action.BLOCK_ON_DEPENDENCY.value]
        was_blocked = bool(previous) and previous[-1].get("action") == Action.BLOCK_ON_DEPENDENCY.value
        assessment = evaluate_dependencies(
            pr_number, prs, edges, integration_ref=self._integration_branch(), was_blocked=was_blocked, task_id=task_id
        )
        self.record(assessment.decision)
        if apply and assessment.refresh_required:  # landed dependencies: refresh even if this PR was never seen blocked
            if assessment.retarget_base_to:
                self.pull_requests.set_base(pr_number, assessment.retarget_base_to)
            self.reconcile_base(task_id, dependency_landed=True)
        return assessment

    def _integration_branch(self) -> str:
        ref = self.integration_ref.removeprefix("refs/heads/")
        return re.sub(r"^refs/remotes/[^/]+/", "", ref)

    def _discover_stack_parents(self, pr_number: int, prs: dict[int, PullRequest | None]) -> None:
        """Stacking is also implied by a PR's base branch being another PR's head branch, declared or not: ask the host who owns it."""
        assert self.pull_requests is not None
        current = prs.get(pr_number)
        for _ in range(8):  # a stack deeper than this is a planning error, not something to walk forever
            if current is None or current.base_ref == self._integration_branch():
                return
            parent = self.pull_requests.find_by_head(current.base_ref)
            if parent is None or parent.number == current.number or parent.number in prs:
                return
            prs[parent.number] = parent
            current = parent

    # --- capabilities 6 and 7: CI ----------------------------------------------------------------------------------------------------

    def assess_ci(
        self,
        task_id: str,
        candidate_sha: str,
        base_sha: str,
        *,
        dependency_sha: str | None = None,
        scope: TaskScope | None = None,
        observations: Iterable[TestObservation] = (),
        reruns_left: int = 1,
        candidate_changed_files: Iterable[str] | None = None,
    ) -> AutonomyDecision:
        if self.hosted_ci is None:
            raise RuntimeError("a HostedCI adapter is required to diagnose CI")
        spent = sum(
            1
            for row in self.store.conn.execute("SELECT payload FROM audit_events WHERE event_type=?", (CI_RERUN_EVENT,))
            if json.loads(row["payload"]).get("task_id") == task_id and json.loads(row["payload"]).get("candidate_sha") == candidate_sha
        )
        reruns_left = max(0, reruns_left - spent)  # the budget is durable (counted per request, not per distinct decision)
        candidate_run = self.hosted_ci.run_for(candidate_sha)
        base_run = self.hosted_ci.run_for(base_sha)  # compared before anything is concluded about the candidate
        dependency_run = self.hosted_ci.run_for(dependency_sha) if dependency_sha else None
        found = list(observations)
        if candidate_run is not None:
            for gate in candidate_run.gates.values():
                found.extend(observations_from_log(gate.log))
        if candidate_changed_files is None:
            candidate_changed_files = self._changed_by(candidate_sha, base_sha)
        diagnosis = diagnose_ci(
            candidate_run, base_run, dependency=dependency_run, candidate_sha=candidate_sha, observations=found, candidate_changed_files=candidate_changed_files
        )
        requester = getattr(self.hosted_ci, "rerun", None)
        decision = plan_ci_response(diagnosis, task_id=task_id, scope=scope, reruns_left=reruns_left, rerun_supported=callable(requester))
        for gate in diagnosis.gates:
            if gate.klass is CIClass.BASELINE_FAILURE:  # recorded as deferred work; never "fixed" as part of this task
                record_deferred(self.store, task_id, DeferredItem(f"gate {gate.gate} already fails on base {base_sha[:7]}", "ci", None, candidate_sha))
        self.last_ci_diagnosis = diagnosis
        if decision.action is Action.RERUN_CI:
            retry = [g for g in (candidate_run.gates.values() if candidate_run else ()) if g.conclusion.failed or g.conclusion is Conclusion.TIMED_OUT]
            if callable(requester) and requester(candidate_sha, retry):
                record_audit(self.store, CI_RERUN_EVENT, {"task_id": task_id, "candidate_sha": candidate_sha})  # only real requests spend the budget
            else:  # the host refused or cannot rerun: say so, do not pretend a retry happened
                decision = unresolved_ci_escalation(
                    diagnosis, diagnosis.overall, decision.condition, task_id, decision.shas, decision.observed, decision.detail, retried=False
                )
        return self.record(decision)

    def _changed_by(self, candidate_sha: str, base_sha: str) -> list[str] | None:
        """Paths the candidate itself changed (against its merge base with `base_sha`), or None when git cannot say."""
        try:
            if not (self.facts.exists(candidate_sha) and self.facts.exists(base_sha)):
                return None
            origin = self.facts.merge_base(base_sha, candidate_sha)
            return self.facts.changed_paths(origin, candidate_sha) if origin else None
        except GitError:
            return None

    # --- capability 8: review -------------------------------------------------------------------------------------------------------

    def assess_review(
        self,
        task_id: str,
        report: ReviewReport,
        scope: TaskScope,
        *,
        candidate_sha: str | None = None,
        independent_required: bool = True,
        candidate_changed_files: tuple[str, ...] = (),
    ) -> ReviewAssessment:
        sha = candidate_sha or str(self.store.latest_candidate(task_id)["sha"])
        assessment = assess_review(
            report, candidate_sha=sha, scope=scope, task_id=task_id, independent_required=independent_required, candidate_changed_files=candidate_changed_files
        )
        for item in assessment.deferred:
            record_deferred(self.store, task_id, item)
        self.record(assessment.decision)
        return assessment

    # --- capability 10: merge policy --------------------------------------------------------------------------------------------------

    def _objective_refusal(self, task_id: str, candidate_sha: str | None = None) -> AutonomyDecision | None:
        if candidate_sha is None:
            latest = self.store.latest_candidate(task_id)
            candidate_sha = str(latest["sha"]) if latest else None
        problem = objective_delivery_problem(self.store, task_id, candidate_sha, self.project)
        if problem is None:
            return None
        return self.record(AutonomyDecision(Condition.MERGE_POLICY_UNSATISFIED, POLICY, Action.WAIT, task_id,
                                           {"reason": problem, "owner": "design_requirements"},
                                           {"candidate": candidate_sha or "none"}, {"task_not_done": True}))

    def _objective_landing_recovery_allowed(self, task_id: str, candidate: str | None = None) -> bool:
        if self.post_merge_checks:
            return False
        if candidate is None:
            latest = self.store.latest_candidate(task_id)
            candidate = str(latest['sha']) if latest else None
        return objective_delivery_problem(self.store, task_id, candidate, self.project, boundary='landing_verification') is None

    def evaluate_merge(
        self,
        task_id: str,
        *,
        ci: CIDiagnosis | None,
        dependencies: DependencyAssessment | None = None,
        mergeable: bool | None = None,
        fetch: bool = False,
    ) -> MergeVerdict:
        refusal = self._objective_refusal(task_id)
        if refusal is not None:
            return MergeVerdict([], refusal)
        prov = self.provenance(task_id)
        ownership = load_ownership(self.store, task_id)
        mutations: list[Mutation] = []
        if ownership is not None:
            mutations = check_ownership(
                ownership, fetch=fetch, recorded_candidate=prov.candidate_sha, execution_running=self._execution_running(task_id)
            ).mutations
        state = None
        if prov.candidate_sha:
            state = base.classify_base(
                self.facts,
                candidate=prov.candidate_sha,
                old_base=prov.baseline_sha,
                new_base=self.facts.resolve(self.integration_ref),
            )
        open_findings = [
            row for row in self.store.open_findings_for_candidate(task_id, prov.candidate_sha or "")
            if severity_blocks(str(row["severity"]))
        ] if prov.candidate_sha else []
        facts = MergeFacts(
            provenance=prov,
            mutations=mutations,
            base=state,
            dependencies=dependencies,
            unresolved_blocking_findings=len(open_findings),
            review_independent=self._review_independent(task_id, prov.candidate_sha),
            ci=ci,
            mergeable=mergeable,
        )
        verdict = self.integration_policy.evaluate(facts, task_id=task_id)
        self.record(verdict.decision)
        return verdict

    def _review_independent(self, task_id: str, candidate_sha: str | None) -> bool:
        if not candidate_sha:
            return False
        rows = self.store.conn.execute(
            "SELECT payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? AND status=?",
            (task_id, candidate_sha, EvidenceKind.REVIEW, EvidenceStatus.PASSED),
        )
        for row in rows:
            try:
                if independent_review_verified(json.loads(row["payload"])):
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def verify_integration(self, task_id: str, candidate_sha: str, *, merge_sha: str | None = None) -> PostMergeVerdict:
        """After integration: record the resulting main SHA, verify landed content and run post-merge checks."""
        prov = self.provenance(task_id)
        if merge_sha is None:
            merge_sha = self._recorded_landing(task_id, candidate_sha)
        verdict = verify_integration(
            self.facts,
            integration_ref=self.integration_ref,
            candidate_sha=candidate_sha,
            baseline_sha=prov.baseline_sha,
            merge_sha=merge_sha,
            post_merge_checks=self.post_merge_checks,
            task_id=task_id,
        )
        assert verdict.decision is not None
        if verdict.verified:
            record_audit(
                self.store,
                INTEGRATED_EVENT,
                {"task_id": task_id, "candidate_sha": candidate_sha, "integration_sha": verdict.integration_sha, "ref": self.integration_ref},
            )
        self.record(verdict.decision)
        return verdict

    def merge_when_ready(
        self,
        task_id: str,
        pr_number: int,
        *,
        ci: CIDiagnosis | None = None,
        method: str = "squash",
        remote: str | None = None,
    ) -> AutonomyDecision:
        """Merge the PR only when `IntegrationPolicy` is satisfied, pinned to the exact validated head, then verify before DONE."""
        if self.pull_requests is None:
            raise RuntimeError("a PullRequestAdapter is required to merge")
        try:
            return self._merge_when_ready(task_id, pr_number, ci, method, remote)
        except GitHubAuthorizationError as error:
            return self.record(
                AutonomyDecision(
                    Condition.MERGE_POLICY_UNSATISFIED,
                    POLICY,
                    Action.ESCALATE_TO_FOUNDER,
                    task_id,
                    {"pr": str(pr_number), "github_status": str(error.status)},
                    {},
                    {},
                    authorization_escalation(error, f"permission to read and merge pull request #{pr_number}"),
                )
            )
        except GitHubRateLimited as error:
            return self.record(
                AutonomyDecision(
                    Condition.MERGE_POLICY_UNSATISFIED,
                    POLICY,
                    Action.WAIT,
                    task_id,
                    {"pr": str(pr_number), "reason": "github_rate_limited"},
                    {},
                    {"retry_after_seconds": error.retry_after},
                )
            )

    def _merge_when_ready(self, task_id: str, pr_number: int, ci: CIDiagnosis | None, method: str, remote: str | None) -> AutonomyDecision:
        assert self.pull_requests is not None
        refusal = self._objective_refusal(task_id)
        if refusal is not None and not self._objective_landing_recovery_allowed(task_id):
            return refusal
        existing = self.pull_requests.get(pr_number)
        if existing is not None and existing.state is PRState.MERGED:
            # Already merged (a retry after the host merged but the landing was not yet observable): verify, never merge or refresh again.
            known = self.provenance(task_id)
            candidate = known.candidate_sha
            if candidate is None or (existing.head_sha and existing.head_sha != candidate):
                return self.record(self._pr_head_moved(task_id, pr_number, candidate or "none", existing.head_sha))
            if existing.base_ref != self._integration_branch():
                return self.record(
                    AutonomyDecision(
                        Condition.MERGE_POLICY_UNSATISFIED,
                        POLICY,
                        Action.WAIT,
                        task_id,
                        {"pr": str(pr_number), "base_mismatch": f"{existing.base_ref} != {self._integration_branch()}"},
                        {"candidate": candidate},
                        {"merged": True, "note": "merged into another branch: it has not landed on the integration branch"},
                    )
                )
            if known.evidence_problems():  # a merge nobody validated or reviewed is not a completion
                return self.record(
                    AutonomyDecision(
                        Condition.EVIDENCE_NOT_BOUND_TO_CANDIDATE,
                        POLICY,
                        Action.REVOKE_EVIDENCE_REQUIRE_REVALIDATION,
                        task_id,
                        {"pr": str(pr_number), "problems": "; ".join(known.evidence_problems())[:300]},
                        {"candidate": candidate},
                        {"merged": True, "task_not_done": True},
                    )
                )
            return self._finalize_landing(task_id, candidate, pr_number, existing.merge_commit_sha, method, remote)
        if refusal is not None:
            return refusal  # Recovery admits only verification of an already merged PR, never another merge.
        if remote:  # judge against the base as it is now, not as it was when this clone last looked
            fetched = self.facts.fetch_branch(remote, self._integration_branch())
            if fetched.returncode != 0:
                return self.record(
                    AutonomyDecision(
                        Condition.MERGE_POLICY_UNSATISFIED,
                        POLICY,
                        Action.WAIT,
                        task_id,
                        {"pr": str(pr_number), "reason": "base_unobservable"},
                        {},
                        {"fetch_error": fetched.stderr.strip()[:200]},
                    )
                )
            refreshed = self.reconcile_base(task_id)
            if refreshed is not None and refreshed.action in {
                Action.REFRESH_CANDIDATE,
                Action.CREATE_RETARGETED_CANDIDATE,
                Action.RECONSTRUCT_ON_NEW_BASE,
                Action.ESCALATE_TO_FOUNDER,
            }:
                return refreshed  # the candidate changed (or needs a human): nothing is merged on the old evidence
        prov = self.provenance(task_id)
        pr = self.pull_requests.get(pr_number)
        if pr is None or prov.candidate_sha is None:
            return self.record(
                AutonomyDecision(Condition.MERGE_POLICY_UNSATISFIED, POLICY, Action.WAIT, task_id, {"pr": str(pr_number), "reason": "pull request or candidate unknown"})
            )
        if pr.base_ref != self._integration_branch():
            # Merging is irreversible: the policy was evaluated against the integration branch, so the PR must target exactly it.
            return self.record(
                AutonomyDecision(
                    Condition.MERGE_POLICY_UNSATISFIED,
                    POLICY,
                    Action.WAIT,
                    task_id,
                    {"pr": str(pr_number), "base_mismatch": f"{pr.base_ref} != {self._integration_branch()}"},
                    {"candidate": prov.candidate_sha},
                    {"merged": False, "required": "retarget the PR to the integration branch first"},
                )
            )
        dependencies = None
        if any(edge.pr == pr_number for edge in self.declared_dependencies()):
            dependencies = self.assess_dependencies(task_id, pr_number, apply=False)
        verdict = self.evaluate_merge(task_id, ci=ci, dependencies=dependencies, mergeable=pr.mergeable)
        if not verdict.may_merge:
            return verdict.decision
        if pr.head_sha != prov.candidate_sha:
            return self.record(self._pr_head_moved(task_id, pr_number, prov.candidate_sha, pr.head_sha))
        refusal = self._objective_refusal(task_id, prov.candidate_sha)
        if refusal is not None:
            return refusal
        result = self.pull_requests.merge(pr_number, prov.candidate_sha, method)
        if not result.merged:
            if result.reason == "head_sha_mismatch":
                return self.record(self._pr_head_moved(task_id, pr_number, prov.candidate_sha, "unknown-after-validation"))
            return self.record(
                AutonomyDecision(
                    Condition.MERGE_POLICY_UNSATISFIED, POLICY, Action.WAIT, task_id, {"pr": str(pr_number), "merge_refused": result.reason[:120]}, {"candidate": prov.candidate_sha}
                )
            )
        return self._finalize_landing(task_id, prov.candidate_sha, pr_number, result.sha, method, remote)

    def _finalize_landing(self, task_id: str, candidate_sha: str, pr_number: int, merge_sha: str | None, method: str, remote: str | None) -> AutonomyDecision:
        """The host merged `candidate_sha`: observe the landing, verify its content, and only then record integration and DONE."""

        refusal = self._objective_refusal(task_id, candidate_sha)
        if refusal is not None and not self._objective_landing_recovery_allowed(task_id, candidate_sha):
            return refusal
        result = MergeOutcome(True, merge_sha)
        if remote:
            fetched = self.facts.fetch_branch(remote, self._integration_branch())
            if fetched.returncode != 0:
                return self.record(
                    AutonomyDecision(
                        Condition.POST_MERGE_VERIFICATION_FAILED,
                        POLICY,
                        Action.WAIT,
                        task_id,
                        {"pr": str(pr_number), "reason": "base_unobservable_after_merge"},
                        {"candidate": candidate_sha},
                        {"fetch_error": fetched.stderr.strip()[:200], "merged": True, "retry": "run again: the PR is merged and will only be verified"},
                    )
                )
        refusal = self._objective_refusal(task_id, candidate_sha)
        if refusal is not None and not self._objective_landing_recovery_allowed(task_id, candidate_sha):
            return refusal
        execution_id = self.store.start_execution(task_id=task_id, claim_id=None, kind=ExecutionKind.INTEGRATION,
                                                  candidate_sha=candidate_sha, actor="stagemesh-supervisor", **owner_execution_fields())
        try:
            post = self.verify_integration(task_id, candidate_sha, merge_sha=result.sha)
            if not post.verified:
                self.store.finish_execution(execution_id, ExecutionStatus.FAILED, candidate_sha,
                                              result="landing_checks_not_verified" if self.post_merge_checks else "landing_not_verified")
                return post.decision  # type: ignore[return-value]
            bound = contract_for_candidate(self.store, task_id, candidate_sha, self.project)
            self.store.add_evidence(task_id, candidate_sha, EvidenceKind.INTEGRATION, EvidenceStatus.PASSED, {
                **bound.evidence_payload(), "integrator": "pull_request_merge", "pull_request": pr_number,
                "merge_method": method, "integration_ref": self.integration_ref, "integration_ref_after": post.integration_sha,
                "merge_commit_sha": result.sha, "integration_execution_id": execution_id, "findings": [],
                "independent_review_verified": self._review_independent(task_id, candidate_sha),
            })
            self.store.finish_execution(execution_id, ExecutionStatus.SUCCEEDED, candidate_sha)
        except BaseException:
            self.store.finish_execution(execution_id, ExecutionStatus.FAILED, candidate_sha, result="landing_verification_interrupted")
            raise
        refusal = self._objective_refusal(task_id, candidate_sha)
        if refusal is not None:
            return refusal
        self.store.advance_task(task_id, Stage.DONE)
        return self.record(
            AutonomyDecision(
                Condition.MERGE_POLICY_SATISFIED,
                POLICY,
                Action.MERGE,
                task_id,
                {"pr": str(pr_number), "method": method},
                {"candidate": candidate_sha, "merge": result.sha or "none", "integration": post.integration_sha or "unknown"},
                {"verified": True, "task_stage": "DONE", "head_pinned": True},
            )
        )

    def _pr_head_moved(self, task_id: str, pr_number: int, validated: str, observed: str) -> AutonomyDecision:
        """The PR branch no longer points at the validated candidate: someone else wrote to it. Nothing is merged or adopted."""
        key = _task_key(task_id)
        replacement = f"refs/heads/pr-{pr_number}-sm-{validated[:7]}"
        if self.facts.exists(validated):
            self.facts.ensure_ref(replacement, validated)
        quarantine = None
        if self.facts.exists(observed):
            quarantine = f"refs/stagemesh/quarantine/{key}/{observed[:12]}"
            self.facts.ensure_ref(quarantine, observed)
        return AutonomyDecision(
            Condition.EXTERNAL_WORKSPACE_MUTATION,
            POLICY,
            Action.FAIL_CLOSED_QUARANTINE,
            task_id,
            {"mutation": "PR_HEAD_MOVED", "pr": str(pr_number)},
            {"validated_head": validated, "observed_head": observed},
            {
                "adopted": False,
                "merged": False,
                "quarantine_ref": quarantine,
                "replacement_branch": replacement,
                "evidence_for_observed_head": "none: validation and review are bound to the validated head only",
            },
        )

    def finish_task(self, task_id: str, *, operational_interventions: int = 0, notes: str = "") -> bool:
        """After a verified DONE, record the outcome for the ten-task Founder Hands-Off streak. Refuses to record an unverified DONE."""
        if self._objective_refusal(task_id) is not None:
            return False
        task = self.store.get_task(task_id)
        prov = self.provenance(task_id)
        if task is None or task["stage"] != Stage.DONE or prov.integration_sha is None:
            return False
        escalations = tuple(
            str(d["escalation"]["reason"]) for d in decision_trace(self.store, task_id) if d.get("escalation")
        )
        outcome = TaskOutcome(task_id, True, operational_interventions, escalations, notes)
        already = self.store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type=? AND json_extract(payload, '$.task_id')=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (OUTCOME_EVENT, task_id),
        ).fetchone()
        if already is not None:
            previous = json.loads(already["payload"])
            if previous.get("completed") and previous.get("operational_interventions") == operational_interventions:
                return self._objective_refusal(task_id) is None
        if self._objective_refusal(task_id) is not None:
            return False
        record_task_outcome(self.store, outcome)
        return True

    # --- recovery policy (K) and destructive operations (L) -----------------------------------------------------------------------------

    def _assess_execution(self, task_id: str, execution_id: str, age_seconds: float) -> AutonomyDecision:
        from ..provider_operations import recovery_problem
        problem = recovery_problem(self.store, execution_id=execution_id, project=getattr(self, "project", None))
        if problem is not None:
            if problem == 'legacy_operation_live':
                return AutonomyDecision(Condition.EXECUTION_IDENTITY_LIVE, "provider-operation/v1", Action.WAIT,
                    task_id, observed={"execution": execution_id}, detail={"reason": problem, "automatic_replacement_allowed": False})
            return AutonomyDecision(Condition.EXECUTION_IDENTITY_UNKNOWN, "provider-operation/v1", Action.HOLD_FAIL_CLOSED,
                task_id, observed={"execution": execution_id}, detail={"reason": problem, "automatic_replacement_allowed": False})
        saved = self.store.execution_process_identity(execution_id)
        state = classify_process(saved, process_identity(saved.pid))
        execution = self.store.conn.execute("SELECT * FROM executions WHERE id=?", (execution_id,)).fetchone()
        if execution_tree_unresolved(execution):
            return AutonomyDecision(
                Condition.EXECUTION_IDENTITY_LIVE if state == "LIVE" else Condition.EXECUTION_IDENTITY_UNKNOWN,
                ("validation-tree-ownership/v1" if validation_tree_unresolved(execution) else "process-tree-ownership/v1"), Action.WAIT if state == "LIVE" else Action.HOLD_FAIL_CLOSED,
                task_id, observed={"execution": execution_id, "parent_identity": state},
                detail={"reason": tree_description(execution) + " cleanup unconfirmed", "automatic_replacement_allowed": False},
            )
        return decide_execution_recovery(task_id, execution_id, state, age_seconds=age_seconds, policy=self.recovery_policy)

    def assess_execution(self, task_id: str, execution_id: str, *, age_seconds: float = 0.0) -> AutonomyDecision:
        """Decide only (no side effects): LIVE waits, DEAD may be released, UNKNOWN is held or fenced, never released."""
        return self.record(self._assess_execution(task_id, execution_id, age_seconds))

    def recover_execution(self, task_id: str, execution_id: str, *, age_seconds: float = 0.0) -> AutonomyDecision:
        """Decide and act. A provably dead execution is released; an unknown one is fenced onto a replacement worktree."""
        decision = self._assess_execution(task_id, execution_id, age_seconds)
        if decision.action is Action.RELEASE_DEAD_EXECUTION:
            if not self.store.recover_stale_execution_claim(execution_id, "DEAD_PROCESS_IDENTITY"):
                self.store.mark_orphan_running_execution_failed(execution_id, "DEAD_PROCESS_IDENTITY")
        elif decision.action is Action.FENCE_AND_REPLACE_EXECUTION:
            decision = replace(decision, detail={**decision.detail, **self._fence(task_id, execution_id)})
        return self.record(decision)

    def recover_unknown(self, task_id: str, execution_id: str) -> bool:
        """Coordinator hook for an UNKNOWN-identity execution: True when it was fenced and the task may proceed, False to keep waiting."""
        row = self.store.conn.execute("SELECT started_at FROM executions WHERE id=?", (execution_id,)).fetchone()
        age = max(0.0, time.time() - float(row["started_at"])) if row is not None else 0.0
        decision = self.recover_execution(task_id, execution_id, age_seconds=age)
        return decision.action is Action.FENCE_AND_REPLACE_EXECUTION

    def _fence(self, task_id: str, execution_id: str) -> dict[str, object]:
        """Preserve the old worktree untouched, release the claim without declaring death, continue on a new worktree generation."""
        from ..provider_operations import recovery_problem
        if problem := recovery_problem(self.store, execution_id=execution_id, project=getattr(self, "project", None)):
            raise ValueError(problem)
        execution = self.store.conn.execute("SELECT * FROM executions WHERE id=?", (execution_id,)).fetchone()
        if execution_tree_unresolved(execution):
            raise ValueError(tree_description(execution) + " cleanup unconfirmed; replacement refused")
        key = _task_key(task_id)
        old_path = task_workspace(self.project, task_id)
        preserved: str | None = None
        if (old_path / ".git").exists():
            snapshot = GitFacts(old_path).snapshot_worktree(old_path, f"StageMesh fence of {task_id}: execution {execution_id} identity unknown")
            if snapshot:
                preserved = f"refs/stagemesh/quarantine/{key}/{snapshot[:12]}"
                self.facts.ensure_ref(preserved, snapshot)
        candidate = self.store.latest_candidate(task_id)
        start = str(candidate["sha"]) if candidate is not None else self.store.task_baseline(task_id) or self.facts.resolve("HEAD")
        if start is None:
            raise GitError(f"cannot fence {task_id}: no commit to start the replacement worktree from")
        if not self.store.fence_unknown_execution(execution_id, "process identity UNKNOWN; replaced under the explicit recovery policy"):
            raise ValueError("execution fencing refused; replacement not created")
        old, new = advance_worktree_generation(self.project, task_id)
        with _WORKTREE_CREATION:
            self.facts.git.run("worktree", "add", "--detach", str(new), start)
            # no `git config user.*`: worktrees share the repository config (see git_identity)
        self.claim_workspace(task_id, new)
        return {
            "fenced_execution_status": "UNKNOWN",
            "old_worktree": str(old),
            "new_worktree": str(new),
            "replacement_starts_at": start,
            "preserved_old_state_ref": preserved,
        }

    def assess_git_operation(self, task_id: str, request: GitOperationRequest) -> AutonomyDecision:
        decision = decide_git_operation(request, task_id=task_id)
        if decision.action in {Action.PRESERVE_THEN_PROCEED, Action.USE_REPLACEMENT_BRANCH} and request.target_sha and self.facts.exists(request.target_sha):
            ref = f"refs/stagemesh/preserved/{_task_key(task_id)}/{request.target_sha[:12]}"
            self.facts.ensure_ref(ref, request.target_sha)
            decision = replace(decision, detail={**decision.detail, "preserved_ref": ref})
        return self.record(decision)

    def _destructive_cleanup(
        self,
        task_id: str,
        work: GitFacts,
        target: str,
        reason: str,
        *,
        snapshot: str | None = None,
    ) -> bool:
        """Policy-check, preserve, execute, and audit a reset/clean pair used by supervisor recovery."""
        return execute_preserved_cleanup(
            self.store,
            self.project,
            task_id,
            work.path,
            target,
            reason,
            snapshot=snapshot,
            recorder=self.record,
        ).completed

    # --- coordinator guard ----------------------------------------------------------------------------------------------------------------

    def allow(self, stage: Stage, task_id: str, sha: str) -> bool:
        """Coordinator hook: False keeps the task where it is. Never raises, never adopts."""
        try:
            if self.check_workspace(task_id) is not None:
                return False
            if stage is Stage.INTEGRATE and self.hosted_ci is not None and not self._ci_allows(task_id, sha):
                return False
            if stage is Stage.INTEGRATE:
                problems = self.provenance(task_id).evidence_problems()
                if problems:
                    self.record(
                        AutonomyDecision(
                            Condition.EVIDENCE_NOT_BOUND_TO_CANDIDATE,
                            POLICY,
                            Action.REVOKE_EVIDENCE_REQUIRE_REVALIDATION,
                            task_id,
                            {"problems": "; ".join(problems)[:300]},
                            {"candidate": sha},
                        )
                    )
                    return False
            return True
        except GitHubAuthorizationError as error:
            self.record(
                AutonomyDecision(
                    Condition.CI_GENUINE_UNKNOWN,
                    POLICY,
                    Action.ESCALATE_TO_FOUNDER,
                    task_id,
                    {"reason": "github_authorization_required", "github_status": str(error.status)},
                    {"candidate": sha},
                    {},
                    authorization_escalation(
                        error,
                        "permission to read GitHub check runs for the candidate and integration base",
                    ),
                )
            )
            return False
        except GitHubRateLimited as error:
            self.record(
                AutonomyDecision(
                    Condition.CI_PENDING,
                    POLICY,
                    Action.WAIT,
                    task_id,
                    {"reason": "github_rate_limited"},
                    {"candidate": sha},
                    {"retry_after_seconds": error.retry_after},
                )
            )
            return False
        except GitHubAdapterError as error:
            self.record(
                AutonomyDecision(
                    Condition.CI_GENUINE_UNKNOWN,
                    POLICY,
                    Action.HOLD_FAIL_CLOSED,
                    task_id,
                    {"reason": "github_ci_unavailable", "github_status": str(error.status)},
                    {"candidate": sha},
                )
            )
            return False
        except OSError as error:
            self.record(
                AutonomyDecision(
                    Condition.CI_GENUINE_UNKNOWN,
                    POLICY,
                    Action.HOLD_FAIL_CLOSED,
                    task_id,
                    {"reason": "github_ci_transport_unavailable", "error_type": type(error).__name__},
                    {"candidate": sha},
                )
            )
            return False
        except GitError:
            return False  # cannot observe the workspace: fail closed

    def _ci_allows(self, task_id: str, sha: str) -> bool:
        """Hosted-CI gate before integration: diagnose against base CI; remediate only what the candidate itself broke."""
        base_sha = self.facts.resolve(self.integration_ref)
        if base_sha is None:
            return False
        decision = self.assess_ci(task_id, sha, base_sha, scope=self._scope(task_id, sha))
        diagnosis = self.last_ci_diagnosis
        assert diagnosis is not None
        if not diagnosis.gates:
            return False  # CI has reported nothing for the candidate or base: absence of evidence is not a pass
        if not diagnosis.merge_blockers(
            allow_baseline_failures=self.integration_policy.allow_baseline_ci_failures,
            baseline_requires_detail=self.integration_policy.baseline_requires_detail,
        ):
            return True
        if decision.action in {Action.REMEDIATE_CANDIDATE, Action.FIX_TEST_FIXTURE}:
            self._send_back_for_ci_remediation(task_id, sha, diagnosis, decision)
        return False

    def _scope(self, task_id: str, sha: str) -> TaskScope | None:
        try:
            return TaskScope.from_contract(contract_for_candidate(self.store, task_id, sha, self.project).contract, deferred_items(self.store, task_id))
        except Exception:  # noqa: BLE001 - scope only refines the response; a missing contract must not hide a CI failure
            return None

    def remediate_from_ci(self, task_id: str, sha: str, diagnosis: CIDiagnosis, decision: AutonomyDecision) -> None:
        """Public entry for callers that diagnosed CI themselves (delivery): same bounded, scoped remediation as the integration guard."""
        self._send_back_for_ci_remediation(task_id, sha, diagnosis, decision)

    def _send_back_for_ci_remediation(self, task_id: str, sha: str, diagnosis: CIDiagnosis, decision: AutonomyDecision) -> None:
        """The implementation agent is told exactly which gates to fix and which already-red gates it must leave alone."""
        from ..remediation import finding_identity

        if not self._candidate_pending(task_id):
            return  # already sent back for this candidate: a repeated pass must not spend the budget again
        fix = [g for g in diagnosis.gates if g.klass in {CIClass.CANDIDATE_REGRESSION, CIClass.BROKEN_FRAGILE_TEST}]
        leave = [g.gate for g in diagnosis.gates if g.klass is CIClass.BASELINE_FAILURE]
        used = self.store.task_remediation_count(task_id, "INTEGRATE")
        if used >= self.max_remediations:
            self.store.block_task(task_id)
            gates = ", ".join(g.gate for g in fix)
            self.record(
                AutonomyDecision(
                    Condition.REMEDIATION_BUDGET_EXHAUSTED,
                    POLICY,
                    Action.ESCALATE_TO_FOUNDER,
                    task_id,
                    {"remediation_attempts": str(used), "gates": gates},
                    {"candidate": sha},
                    {},
                    Escalation(
                        EscalationReason.REMEDIATION_BUDGET_EXHAUSTED,
                        attempted=(
                            f"{used} remediation attempts, each given the CI diagnosis and told which gates to leave alone",
                            "compared every candidate's CI with base CI to rule out baseline and infrastructure failures",
                        ),
                        why_undeterminable=f"gate(s) {gates} keep failing on candidates built to fix them, so either the objective cannot be met as specified or the gate is wrong",
                        smallest_decision=f"Is gate(s) {gates} a hard requirement of this objective, or should it be excluded from the acceptance criteria?",
                    ),
                )
            )
            return
        for gate in fix:
            message = f"hosted CI gate '{gate.gate}': {gate.reason}"
            if gate.new_failing_tests:
                message += f" (new failing tests: {', '.join(gate.new_failing_tests)})"
            if gate.test_defect is not None:
                message = f"hosted CI gate '{gate.gate}': {gate.test_defect.explanation}; do not change production behavior"
            if leave:
                message += f". Do not touch gates that already fail on base: {', '.join(leave)}"
            self.store.upsert_finding(finding_identity(sha, message), task_id, sha, "error", message)
        self.store.add_task_remediation(task_id, "INTEGRATE", sha)
        self.store.advance_task(task_id, Stage.IMPLEMENT)
        record_audit(self.store, "autonomy.ci_remediation_queued", {"task_id": task_id, "candidate_sha": sha, "gates": [g.gate for g in fix], "action": decision.action.value})

    def _recorded_landing(self, task_id: str, candidate_sha: str) -> str | None:
        """The integration ref tip recorded by this candidate's passed INTEGRATION evidence: where it landed, not where the ref is today."""
        row = self.store.conn.execute(
            "SELECT payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? AND status=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (task_id, candidate_sha, EvidenceKind.INTEGRATION, EvidenceStatus.PASSED),
        ).fetchone()
        if row is None:
            return None
        try:
            landed = json.loads(row["payload"]).get("integration_ref_after")
        except (TypeError, ValueError):
            return None
        return str(landed) if landed and self.facts.exists(str(landed)) else None

    def integration_verified(self, task_id: str, sha: str) -> bool:
        return self.verify_integration(task_id, sha).may_mark_done
