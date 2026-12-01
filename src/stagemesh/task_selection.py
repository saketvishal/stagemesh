"""Deterministic choice of the next task when several are eligible.

Order of precedence (lower is better): priority label, preferred (prep/governance/readiness) label, valid contract over one that
needs auto-planning, then the configured tie-breaker. Tasks that are blocked, excluded, waiting on dependencies, in a stale failed
state, objective roots, or unplannable are passed over while fresh work is available. When every otherwise eligible task is waiting
on provider backoff or remediation state, the selector chooses one bounded recovery task so `continue` can keep moving.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .auto_plan import cached_state as _cached_state
from .auto_plan import outside_label_selector, plannable, source_file_scope_problem, task_labels
from .config import TaskSelectionConfig
from .contracts import (
    ContractError,
    bound_contract_from_record,
    canonical_contract_json,
    contract_admission_problem,
    parse_contract,
    task_contract_path,
)
from .domain import EvidenceKind, EvidenceStatus, Stage, TaskStatus
from .objective_roots import objective_root_reason
from .persistence import MAX_CANONICAL_CONTRACT_CHARS, Store
from .scheduling import Scheduler


@dataclass(frozen=True)
class Candidate:
    task_id: str
    title: str
    labels: tuple[str, ...]
    priority_rank: int
    priority_label: str | None
    preferred_rank: int
    preferred_label: str | None
    contract: str  # "valid" | "needs_auto_plan" | "unplannable:<why>"
    tie_value: tuple[Any, ...]
    workload_identity: dict[str, str] | None

    @property
    def key(self) -> tuple[Any, ...]:
        return (
            self.priority_rank,
            self.preferred_rank,
            0 if self.contract == "valid" else 1,
            self.tie_value,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title[:120],
            "labels": list(self.labels),
            "priority": self.priority_label,
            "preferred_label": self.preferred_label,
            "contract": self.contract,
            "tie_value": list(self.tie_value),
            "workload_identity": self.workload_identity,
        }

    def describe(self) -> str:
        parts = [self.priority_label or "no priority label"]
        if self.preferred_label:
            parts.append(f"preferred label {self.preferred_label}")
        parts.append("valid contract" if self.contract == "valid" else "needs auto-planning")
        return ", ".join(parts)


@dataclass
class Selection:
    mode: str  # explicit | single | auto | chosen
    task_id: str
    reason: str
    candidates: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    policy: dict[str, Any] = field(default_factory=dict)
    workload_identity: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "task_id": self.task_id,
            "reason": self.reason,
            "candidates": self.candidates,
            "skipped": self.skipped,
            "policy": self.policy,
            "workload_identity": self.workload_identity,
        }


class SelectionRefusal(Exception):
    def __init__(self, reason: str, message: str, **detail: Any):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.detail = detail


def _first_match(labels: tuple[str, ...], ordered: tuple[str, ...]) -> tuple[int, str | None]:
    folded = {label.casefold() for label in labels}
    for index, wanted in enumerate(ordered):
        if wanted.casefold() in folded:
            return index, wanted
    return len(ordered), None


def _excluded(labels: tuple[str, ...], excluded: tuple[str, ...]) -> str | None:
    folded = {label.casefold() for label in labels}
    return next((label for label in excluded if label.casefold() in folded), None)


def label_selector_reason(label: str) -> str:
    return f"outside label selector {label!r}"


def has_exact_label(labels: tuple[str, ...], wanted: str) -> bool:
    """GitHub label identity is case-insensitive and exact; titles, bodies and substrings never match."""
    return wanted.strip().casefold() in {label.casefold() for label in labels}


POOL_EXHAUSTION_MARKERS = (
    "all_implementation_providers_no_progress",
    "all_implementation_providers_exhausted",
    "all_implementation_providers_failed",
)
POOL_EXHAUSTION_SKIP_SECONDS = 21600.0


_AUTO_RECOVERY_EVENTS = ("task.auto_retried_provider_failure", "task.auto_reintegrated_runtime")


def last_auto_recovery_at(store: Store, task_id: str) -> float:
    """When StageMesh itself last chose to retry this task: failures recorded before that are history, not a reason to skip it."""
    latest = 0.0
    for row in store.conn.execute(
        "SELECT payload, created_at FROM audit_events WHERE event_type IN (?, ?) ORDER BY created_at DESC LIMIT 100",
        _AUTO_RECOVERY_EVENTS,
    ):
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if str(payload.get("task_id")) == task_id:
            latest = max(latest, float(row["created_at"]))
            break
    return latest


def stale_failure(store: Store, task: Any) -> str | None:
    """A previous attempt left this task failed, stale, or temporarily exhausted for autonomous selection."""
    exhausted = recent_provider_pool_exhaustion(store, str(task["id"]))
    if exhausted is not None:
        return exhausted
    candidate = store.latest_candidate(task["id"])
    if candidate is not None:
        row = store.conn.execute(
            "SELECT status, created_at FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (task["id"], candidate["sha"], EvidenceKind.INTEGRATION),
        ).fetchone()
        if (
            row is not None
            and row["status"] == EvidenceStatus.FAILED
            and float(row["created_at"]) > last_auto_recovery_at(store, str(task["id"]))
        ):
            return "latest integration failed"
    pending = store.conn.execute(
        "SELECT stage FROM task_remediations WHERE task_id=? AND cleared=0 ORDER BY created_at DESC LIMIT 1",
        (task["id"],),
    ).fetchone()
    if pending is not None and task["stage"] == Stage.IMPLEMENT:
        return f"remediation pending after failed {pending['stage']}"
    return None


def recent_provider_pool_exhaustion(store: Store, task_id: str) -> str | None:
    rows = store.conn.execute(
        "SELECT payload, created_at FROM audit_events WHERE event_type=? ORDER BY created_at DESC, rowid DESC LIMIT 20",
        ("task.implementation_unsuccessful",),
    ).fetchall()
    now = time.time()
    recovered_at = last_auto_recovery_at(store, task_id)
    for row in rows:
        age = now - float(row["created_at"])
        if age > POOL_EXHAUSTION_SKIP_SECONDS or float(row["created_at"]) <= recovered_at:
            continue
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if str(payload.get("task_id")) != task_id:
            continue
        reason = str(payload.get("reason") or "")
        if any(reason.startswith(marker) for marker in POOL_EXHAUSTION_MARKERS):
            return f"recent provider pool exhaustion ({reason[:160]}); continuing with other eligible tasks until provider/task cooldown clears"
    return None


def contract_state(
    store: Store,
    project: Path,
    task_id: str,
    auto_plan: bool,
    workload_report: dict[str, object] | None = None,
) -> str:
    """Shared read-only admission for selectors, window plans and execution entry points."""
    from .workload_preflight import preflight_workload, task_admission_problem

    workload_report = workload_report or preflight_workload(project, store)
    problem = task_admission_problem(project, store, task_id, report=workload_report)
    if problem:
        return f"unplannable:{problem}"
    record = store.task_contract(task_id)
    path = task_contract_path(project, task_id)
    if record is not None or path is not None:
        try:
            contract = (
                bound_contract_from_record(dict(record)).contract
                if record is not None
                else parse_contract(json.loads(path.read_text(encoding="utf-8")))
            )
            size = len(canonical_contract_json(contract))
        except (OSError, ValueError, ContractError):
            return "unplannable:contract file or frozen binding is invalid"
        problem = contract_admission_problem(contract)
        if problem:
            return f"unplannable:{problem}"
        problem = task_admission_problem(project, store, task_id, contract, workload_report)
        if problem:
            return f"unplannable:{problem}"
        problem = source_file_scope_problem(store, task_id, contract)
        if problem:
            return f"unplannable:{problem}"
        if size > MAX_CANONICAL_CONTRACT_CHARS:
            return "unplannable:contract exceeds the size limit"
        if (
            store.latest_candidate(task_id) is None
        ):  # before any implementation: a contract that cannot be satisfied is not admitted
            from .contract_feasibility import check_contract_feasibility

            report = check_contract_feasibility(project, contract)
            if not report.feasible:
                first = report.conflicts[0]
                more = f" (+{len(report.conflicts) - 1} more)" if len(report.conflicts) > 1 else ""
                return (
                    f"unplannable:contract_policy_conflict: {first.requirement.description[:120]} (required by "
                    f"{first.requirement.source}) must change {', '.join(first.requirement.paths)}; {first.reason}{more}"
                )
        return "valid"
    if not auto_plan:
        return "unplannable:no contract and auto-planning is disabled"
    why = plannable(store, project, task_id)
    if why is not None:
        return f"unplannable:no contract and cannot auto-plan: {why}"
    return "needs_auto_plan"


def _tie_value(store: Store, task: Any, how: str) -> tuple[Any, ...]:
    if how == "created_at":
        created = _cached_state(store, task).get("created_at")
        if isinstance(created, str) and created:
            try:
                return (datetime.fromisoformat(created).timestamp(),)
            except ValueError:
                pass
        return (float(task["created_at"]),)
    source_id = str(task["source_id"] or task["id"])
    return (0, int(source_id), "") if source_id.isdigit() else (1, 0, source_id)


def _collect(
    store: Store, project: Path, policy: TaskSelectionConfig, auto_plan: bool
) -> tuple[list[Candidate], list[Candidate], list[dict[str, str]], dict[str, object]]:
    """Every OPEN task as a viable candidate, an unplannable one, or a skip with its reason."""
    scheduler = Scheduler(store)
    skipped: list[dict[str, str]] = []
    candidates: list[Candidate] = []
    unplannable: list[Candidate] = []
    from .workload_preflight import preflight_workload

    workload_report = preflight_workload(project, store)
    for task in store.tasks():
        task_id = str(task["id"])
        if task["status"] != TaskStatus.OPEN or task["stage"] == Stage.DONE:
            continue
        labels = task_labels(store, task)
        if outside_label_selector(store, task, policy.required_label):
            from .selection_scope import task_problem

            skipped.append(
                {
                    "task_id": task_id,
                    "reason": task_problem(store, task)
                    or label_selector_reason(policy.required_label),
                }
            )
            continue
        objective_reason = objective_root_reason(store, task)
        if objective_reason is not None:
            skipped.append({"task_id": task_id, "reason": objective_reason})
            continue
        decision = scheduler.decision(task_id)
        if not decision.eligible:
            skipped.append({"task_id": task_id, "reason": decision.reason})
            continue
        blocked_by = _excluded(labels, policy.excluded_labels)
        if blocked_by is not None:
            skipped.append({"task_id": task_id, "reason": f"excluded label {blocked_by}"})
            continue
        stale = stale_failure(store, task)
        if stale is not None:
            reason = (
                stale
                if stale.startswith("recent provider pool exhaustion")
                else f"stale failed state ({stale}); continuing with other eligible tasks"
            )
            skipped.append({"task_id": task_id, "reason": reason})
            continue
        candidate = _candidate_from_task(store, project, policy, auto_plan, task, workload_report)
        (unplannable if candidate.contract.startswith("unplannable:") else candidates).append(
            candidate
        )
    return candidates, unplannable, skipped, workload_report


def _candidate_from_task(
    store: Store,
    project: Path,
    policy: TaskSelectionConfig,
    auto_plan: bool,
    task: Any,
    workload_report: dict[str, object] | None = None,
) -> Candidate:
    from .workload_preflight import workload_identity

    labels = task_labels(store, task)
    priority_rank, priority_label = _first_match(labels, policy.priority_labels)
    preferred_rank, preferred_label = _first_match(labels, policy.preferred_labels)
    task_id = str(task["id"])
    return Candidate(
        task_id=task_id,
        title=str(task["title"]),
        labels=labels,
        priority_rank=priority_rank,
        priority_label=priority_label,
        preferred_rank=preferred_rank,
        preferred_label=preferred_label,
        contract=contract_state(store, project, task_id, auto_plan, workload_report),
        tie_value=_tie_value(store, task, policy.tie_breaker),
        workload_identity=(
            workload_identity(workload_report, task_id)
            if workload_report is not None
            else None
        ),
    )


def _policy_info(policy: TaskSelectionConfig) -> dict[str, Any]:
    return {
        "auto_select": policy.auto_select,
        "order": ["priority_label", "preferred_label", "valid_contract", policy.tie_breaker],
        **({"required_label": policy.required_label} if policy.required_label else {}),
        "priority_labels": list(policy.priority_labels),
        "tie_breaker": policy.tie_breaker,
    }


def _recoverable_stale(skipped: list[dict[str, str]], marker: str) -> list[dict[str, str]]:
    return [item for item in skipped if marker in item["reason"]]


def select_next_task(
    store: Store,
    project: Path,
    policy: TaskSelectionConfig,
    *,
    auto_plan: bool = True,
    chooser: Callable[[list[Candidate]], str | None] | None = None,
) -> Selection:
    candidates, unplannable, skipped, workload_report = _collect(
        store, project, policy, auto_plan
    )
    from .workload_preflight import workload_identity

    def selected_identity(task_id: str) -> dict[str, str] | None:
        return workload_identity(workload_report, task_id)
    # Unplannable tasks are passed over while any other task is viable; if nothing else is, the single best one falls through
    # so the run reports its precise contract refusal (missing_contract / auto_plan_failed) instead of "no eligible task".
    pool = candidates or unplannable
    if candidates:
        skipped.extend(
            {"task_id": c.task_id, "reason": c.contract.split(":", 1)[1]} for c in unplannable
        )
    policy_info = _policy_info(policy)
    if not pool:
        remediation_pending = _recoverable_stale(skipped, "remediation pending after failed")
        if remediation_pending:
            recovered = remediation_pending[0]
            return Selection(
                "auto_recovery",
                recovered["task_id"],
                "all otherwise eligible tasks are waiting on remediation; retrying one bounded task automatically",
                [],
                skipped,
                policy_info,
                selected_identity(recovered["task_id"]),
            )
        provider_exhausted = [
            item for item in skipped if item["reason"].startswith("recent provider pool exhaustion")
        ]
        if provider_exhausted:
            recovered = provider_exhausted[0]
            return Selection(
                "auto_recovery",
                recovered["task_id"],
                "all otherwise eligible tasks are waiting on recent provider pool exhaustion; retrying one bounded task automatically",
                [],
                skipped,
                policy_info,
                selected_identity(recovered["task_id"]),
            )
        raise SelectionRefusal(
            "no_eligible_task",
            "no eligible OPEN task" + _skipped_text(skipped),
            skipped=skipped,
            policy=policy_info,
        )
    ranked = sorted(pool, key=lambda c: c.key)
    listing = [c.to_dict() for c in ranked]
    if len(ranked) == 1:
        only = ranked[0]
        return Selection(
            "single",
            only.task_id,
            f"the only eligible task ({only.describe()})",
            listing,
            skipped,
            policy_info,
            only.workload_identity,
        )
    if chooser is not None:
        picked = chooser(ranked)
        if picked is None or picked not in {c.task_id for c in ranked}:
            raise SelectionRefusal(
                "no_selection_made", "no task was chosen", candidates=listing, policy=policy_info
            )
        return Selection(
            "chosen",
            picked,
            "chosen interactively",
            listing,
            skipped,
            policy_info,
            next(item.workload_identity for item in ranked if item.task_id == picked),
        )
    if not policy.auto_select:
        raise SelectionRefusal(
            "multiple_eligible_tasks",
            f"{len(ranked)} eligible tasks ({', '.join(c.task_id for c in ranked)}) and task_selection.auto_select is off; "
            "pass --task <id> or --choose",
            eligible=[c.task_id for c in ranked],
            candidates=listing,
            policy=policy_info,
        )
    best, runner_up = ranked[0], ranked[1]
    if best.key == runner_up.key:
        raise SelectionRefusal(
            "ambiguous_selection",
            f"tasks {best.task_id} and {runner_up.task_id} are tied under the selection policy "
            f"({best.describe()}; tie-breaker {policy.tie_breaker} cannot separate them); pass --task <id> or --choose",
            candidates=listing[:5],
            policy=policy_info,
        )
    reason = (
        f"highest-ranked of {len(ranked)} eligible tasks: {best.describe()}; "
        f"runner-up {runner_up.task_id} ({runner_up.describe()}); {_why_better(best, runner_up, policy)}"
    )
    return Selection(
        "auto",
        best.task_id,
        reason,
        listing,
        skipped,
        policy_info,
        best.workload_identity,
    )


def rank_batch_candidates(
    store: Store, project: Path, policy: TaskSelectionConfig, *, auto_plan: bool = True
) -> tuple[list[Candidate], list[dict[str, str]], dict[str, Any]]:
    """Every task that may be started concurrently, best first. Blocked, excluded, stale-failed, dependency-blocked and
    unplannable tasks are returned as skips while fresh work is available. When every otherwise eligible task is stale
    remediation, one bounded recovery task is returned so parallel continue behaves like single-task continue."""
    candidates, unplannable, skipped, _workload_report = _collect(
        store, project, policy, auto_plan
    )
    skipped.extend(
        {"task_id": c.task_id, "reason": c.contract.split(":", 1)[1], "kind": "unplannable"}
        for c in unplannable
    )
    skipped.extend(
        {"task_id": str(t["id"]), "reason": "blocked"}
        for t in store.tasks()
        if t["status"] == TaskStatus.BLOCKED
    )
    if not candidates and not unplannable:
        remediation_pending = _recoverable_stale(skipped, "remediation pending after failed")
        if remediation_pending:
            task = store.get_task(remediation_pending[0]["task_id"])
            if task is not None:
                candidates.append(_candidate_from_task(store, project, policy, auto_plan, task))
    return sorted(candidates, key=lambda c: (c.key, c.task_id)), skipped, _policy_info(policy)


def _why_better(best: Candidate, other: Candidate, policy: TaskSelectionConfig) -> str:
    if best.priority_rank != other.priority_rank:
        return f"decided by priority label ({best.priority_label or 'none'} beats {other.priority_label or 'none'})"
    if best.preferred_rank != other.preferred_rank:
        return f"decided by preferred label ({best.preferred_label or 'none'} over {other.preferred_label or 'none'})"
    if (best.contract == "valid") != (other.contract == "valid"):
        return "decided by contract readiness (valid contract beats one needing auto-planning)"
    return f"decided by tie-breaker {policy.tie_breaker}"


def _skipped_text(skipped: list[dict[str, str]]) -> str:
    if not skipped:
        return ""
    outside = [s for s in skipped if s["reason"].startswith("outside label selector")]
    inside = [
        s for s in skipped if s not in outside
    ]  # in-label reasons first so they are not buried by unrelated backlog
    text = (
        " (skipped: " + "; ".join(f"{s['task_id']}: {s['reason']}" for s in inside[:10]) + ")"
        if inside
        else ""
    )
    if outside:
        text += f" ({len(outside)} open task(s) {outside[0]['reason']}; no unlabelled fallback)"
    return text
