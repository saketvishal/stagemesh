"""Unattended bounded run window: pick the eligible work, run it in PR mode for a fixed time, stop safely, and say what happened.

`run_window` is the survivor-wave engine wrapped in what unattended use needs and a wave does not:

* automatic task selection (OPEN, eligible, not parked, not blocked, not an objective root, nothing claimed or running);
* a preflight that refuses to start on a stale installed runtime, a damaged ledger, a paused queue, a local `main` that is ahead of or
  diverged from origin, or unavailable providers for the eligible work. Executions whose process is provably
  DEAD are recovered automatically; LIVE or UNKNOWN ones fail closed with the exact operator command;
* a deadline (a clean stop: running tasks finish within their step budget, nothing new starts);
* the wave's stop rules (new orphan events, the same infrastructure failure on two tasks, local `main` moving in PR mode, an execution
  or claim left behind after a runner exited) plus an unwritable report;
* a journal (`window.started` / `window.finished`) so `doctor` can show an interrupted window;
* one operator report: what ran, what completed, which PRs (in merge order, including older wave PRs), what blocked and why, what
  stopped the window, claims and executions left, provider and ledger health, repo state, and the next command.

Coding and verification have separate process capacities. The survivor-wave
engine continuously admits ready work and yields at bounded stage boundaries;
automatic landing remains serialized after the current workers quiesce.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .audit import record_audit
from .auto_plan import AutoPlanError, create_contract, outside_label_selector
from .autonomy.gitfacts import GitFacts
from .block_kinds import (
    BlockKind,
    classify_block,
    reenter_blocked_task,
    reentry_refusal,
    runtime_fingerprint,
)
from .capabilities import CapabilityRegistryError, task_capability_summary
from .concurrency import IntegrationLock, IntegrationLockTimeout, contract_conflict
from .config import StageMeshConfig
from .contracts import ContractError, bound_contract_from_record
from .coordinator import retained_stage_identity
from .delivery_followup import register_pending_follow_ups, repository_of
from .delivery_state import externally_blocked, record_external_block, record_landing_result
from .domain import EvidenceKind, EvidenceStatus, Stage, TaskStatus
from .efficiency import BudgetPolicy, check_window_budget
from .follow_through import consolidate_blockers
from .git import GitError
from .objective_roots import declared_block_detail
from .operator_actions import recover_stale
from .persistence import Store
from .objective_delivery import objective_delivery_problem
from .queue_control import QueueStopControl
from .queue_visibility import queue_control_report
from .readiness import PrLister, build_readiness, format_provider_health, gh_open_wave_prs
from .recovery_decision import STEP_BUDGET_EXHAUSTED, RecoveryAction, RecoveryContext, decide
from .runtime_freshness import RuntimeFreshness, check_runtime
from .scheduling import Scheduler
from .spec_planning import (
    BOUNDARY_PROMOTION,
    check_accountable_approval,
    record_promotion_evidence,
    refusal_detail,
)
from .step_progress import made_progress, progress_state
from .survivor_wave import (
    INTEGRATION_LOCAL,
    INTEGRATION_PR,
    STAGING_REF,
    RepoState,
    TaskRecord,
    WaveHooks,
    WaveReport,
    git_repo_state,
    is_task_pr_branch,
    load_wave_contract,
    ordered_candidate_records,
    prepare_staging_ref,
    run_wave,
    should_advance_baseline,
    should_advance_baseline_to,
    skip_reason,
    staging_target,
)
from .task_selection import contract_state
from .window_journal import record_finished, record_refused, record_started, record_task_context
from .workload_preflight import preflight_workload

if TYPE_CHECKING:
    from .provider_pool import ProviderPool

EXIT_OK, EXIT_STOPPED, EXIT_REFUSED, EXIT_REPORT = 0, 1, 2, 3
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text: str) -> float:
    """`2h`, `90m`, `45s`, `1.5h` or a bare number of seconds."""
    match = _DURATION.match(str(text))
    if not match or float(match.group(1)) <= 0:
        raise ValueError(f"duration must look like 2h, 90m or 45s, got {text!r}")
    return float(match.group(1)) * _UNITS[match.group(2).lower()]


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fatal: bool = True  # a failed fatal check refuses to start the window
    fix: str = ""
    revision: str | None = None
    provider_readiness: Literal["ready", "implementation_only", "temporary_capacity", "blocked"] | None = None
    provider_retry_at: float | None = None
    approved_implementation_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        result = dict(self.__dict__)
        result.pop("approved_implementation_only")
        if self.revision is None:
            result.pop("revision")
        if self.provider_readiness is None:
            result.pop("provider_readiness")
        if self.provider_retry_at is None:
            result.pop("provider_retry_at")
        return result


@dataclass
class WindowOptions:
    duration_seconds: float = 7200.0
    concurrency: int = 2
    verification_concurrency: int = 2
    max_steps_per_task: int = 8
    max_tasks: int = 10
    max_continuations: int = 3  # extra runs a task gets after hitting the step cap, while each run still made progress
    integration_mode: str = INTEGRATION_PR
    open_prs: bool = True
    advance_baselines: bool = True
    auto_merge_ff: bool = False
    required_checks: tuple[str, ...] = ()
    merge_policy: str = "hosted"
    check_app_id: int | None = None
    strict_live: bool = False
    allow_stale_runtime: bool = False
    tasks: list[str] | None = None  # None: pick every eligible task; a list restricts the window to exactly those
    providers: tuple[str, ...] = ()  # empty: project pools; otherwise this run's selected enabled-provider subset
    required_label: str | None = None
    scope_id: str | None = None
    ci_mode: str = "immediate"
    batch_ci: bool = False
    report_path: Path | None = None
    # Explicit authorization to arm ONE scheduled follow-up per delivery this window leaves pending (publication deferred, or a
    # published PR waiting for hosted checks). Its scope is exactly this window's own: publish if PRs are enabled, merge only if
    # automatic merging was requested. Off unless asked for.
    follow_up: bool = False
    follow_up_interval_seconds: int = 600
    follow_up_ttl_seconds: int = 86400
    draft_prs: bool = False

    def __post_init__(self) -> None:
        if self.draft_prs and (self.integration_mode != INTEGRATION_PR or not self.open_prs or self.auto_merge_ff):
            raise ValueError("draft pull requests require PR publication without automatic merging")
        if self.ci_mode == "batch":
            self.batch_ci = True
        elif self.batch_ci:
            self.ci_mode = "batch"


def resolve_merge_defaults(config: StageMeshConfig, args: Any) -> dict[str, Any]:
    """Explicit command options override reviewed project defaults; required checks accumulate."""
    policy = getattr(args, "merge_policy", None)
    manual = getattr(args, "pr_only", False)
    if manual and policy is not None:
        raise ValueError("--pr-only cannot be combined with --merge-policy")
    mode = ("pr_only" if manual else policy or
            ("hosted" if getattr(args, "auto_merge_ff", False) else config.merging.mode))
    automatic = mode != "pr_only"
    checks = tuple(dict.fromkeys((*config.merging.required_checks,
        *(c.strip() for c in (getattr(args, "required_checks", "") or "").split(",") if c.strip()))))
    concurrency = args.concurrency if args.concurrency is not None else (1 if automatic else 2)
    return {"auto_merge_ff": automatic, "merge_policy": mode if automatic else "hosted",
            "required_checks": checks, "check_app_id": config.merging.check_app_id, "concurrency": concurrency}


@dataclass
class WindowReport:
    window_id: str
    options: WindowOptions
    started_at: float = 0.0
    finished_at: float = 0.0
    preflight: list[Check] = field(default_factory=list)
    recovered: list[dict[str, Any]] = field(default_factory=list)
    selected: list[str] = field(default_factory=list)
    reentered: list[dict[str, Any]] = field(default_factory=list)  # recoverable blocks reconsidered this window
    merged_prs: list[dict[str, Any]] = field(default_factory=list)
    landing_results: list[dict[str, Any]] = field(default_factory=list)
    initial_repo_state: RepoState | None = None
    final_repo_state: RepoState | None = None
    continued: list[dict[str, Any]] = field(default_factory=list)  # step-capped tasks resumed from their recorded state
    not_selected: dict[str, str] = field(default_factory=dict)
    waves: list[WaveReport] = field(default_factory=list)
    refused: bool = False
    stop_reason: str | None = None
    time_limit_reached: bool = False
    task_limit_reached: bool = False
    report_error: str | None = None
    interrupted: bool = False
    readiness: dict[str, Any] | None = None
    open_wave_prs: list[dict[str, Any]] = field(default_factory=list)
    follow_ups: list[dict[str, Any]] = field(default_factory=list)  # deliveries left pending and how each is followed
    ci_wait_seconds: float = 0.0
    duplicate_runs_avoided: int = 0
    batch_results: list[dict[str, Any]] = field(default_factory=list)
    capability_usage: dict[str, dict[str, Any]] = field(default_factory=dict)
    next_command: str = ""
    scope: dict[str, Any] | None = None

    @property
    def tasks(self) -> list[Any]:
        """One record per task: the latest run of it, with how many runs the window gave it."""
        latest: dict[str, Any] = {}
        runs: dict[str, int] = {}
        child_steps: dict[str, int] = {}
        for wave in self.waves:
            for task in wave.tasks:
                if task.outcome in ("skipped", "not_started") and task.task_id in latest:
                    continue
                runs[task.task_id] = runs.get(task.task_id, 0) + 1
                child_steps[task.task_id] = child_steps.get(task.task_id, 0) + task.child_steps
                latest[task.task_id] = task
        return [
            replace(task, runs=runs[task_id], child_steps=child_steps[task_id])
            for task_id, task in latest.items()
        ]

    @property
    def stopped_early(self) -> bool:
        return self.refused or any(wave.stopped_early for wave in self.waves)

    @property
    def no_progress_reason(self) -> str | None:
        """Set when the window attempted tasks, delivered none, and every attempted task ended NO_PROGRESS."""
        attempted = [task for task in self.tasks if task.outcome not in ("skipped", "not_started")]
        if not attempted or self.merged_prs or any(task.outcome == "done" for task in attempted):
            return None
        if not all(task.outcome == "open" and task.stop_reason == "NO_PROGRESS" for task in attempted):
            return None
        return (f"no task delivered: {len(attempted)} attempted task(s) ended NO_PROGRESS ("
                + ", ".join(task.task_id for task in attempted)
                + "); the provider made no usable change - inspect with `stagemesh doctor`, then rerun")

    @property
    def admission_refusal_reason(self) -> str | None:
        """A window that delivered nothing and only hit admission refusals did not succeed."""
        attempted = [task for task in self.tasks if task.outcome not in ("skipped", "not_started")]
        if not attempted or self.merged_prs or any(task.outcome == "done" for task in attempted):
            return None
        if not all(
            task.outcome == "open" and str(task.stop_reason or "").startswith("REFUSED:")
            for task in attempted
        ):
            return None
        return (
            f"no task delivered: {len(attempted)} attempted task(s) were refused before delivery ("
            + ", ".join(task.task_id for task in attempted)
            + "); follow the task-specific next action below"
        )

    @property
    def ok(self) -> bool:
        return not self.refused and not self.interrupted and self.stop_reason is None and all(wave.ok for wave in self.waves) and self.report_error is None

    @property
    def exit_code(self) -> int:
        if self.refused:
            return EXIT_REFUSED
        if self.report_error:
            return EXIT_REPORT
        return EXIT_OK if self.ok else EXIT_STOPPED

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for task in self.tasks:
            counts[task.outcome] = counts.get(task.outcome, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        first, last = (self.waves[0], self.waves[-1]) if self.waves else (None, None)
        return {
            "window_id": self.window_id,
            "scope": self.scope,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "refused": self.refused,
            "interrupted": self.interrupted,
            "stop_reason": self.stop_reason,
            "time_limit_reached": self.time_limit_reached,
            "task_limit_reached": self.task_limit_reached,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "options": {
                "required_label": self.options.required_label,
                "scope_id": self.options.scope_id,
                "duration_seconds": self.options.duration_seconds,
                "concurrency": self.options.concurrency,
                "verification_concurrency": self.options.verification_concurrency,
                "max_steps_per_task": self.options.max_steps_per_task,
                "max_tasks": self.options.max_tasks,
                "providers": list(self.options.providers),
                "integration_mode": self.options.integration_mode,
                "open_prs": self.options.open_prs,
                "draft_prs": self.options.draft_prs,
                "strict_live": self.options.strict_live,
                "auto_merge_ff": self.options.auto_merge_ff,
                "ci_mode": self.options.ci_mode,
                "batch_ci": self.options.batch_ci,
                "required_checks": list(self.options.required_checks),
                "merge_policy": self.options.merge_policy,
                "check_app_id": self.options.check_app_id,
                "follow_up": self.options.follow_up,
            },
            "follow_ups": self.follow_ups,
            "ci_wait_seconds": self.ci_wait_seconds,
            "duplicate_runs_avoided": self.duplicate_runs_avoided,
            "batch_results": self.batch_results,
            "preflight": [check.to_dict() for check in self.preflight],
            "recovered": self.recovered,
            "selected": self.selected,
            "reentered": self.reentered,
            "continued": self.continued,
            "not_selected": self.not_selected,
            "counts": self.counts(),
            "capacity": [wave.capacity for wave in self.waves if wave.capacity],
            "orphan_events_before": None if first is None else first.orphan_events_before,
            "orphan_events_after": None if last is None else last.orphan_events_after,
            "main_moved": any(wave.main_moved for wave in self.waves) or bool(
                self.initial_repo_state and self.final_repo_state
                and self.initial_repo_state.main_sha != self.final_repo_state.main_sha),
            "merged_prs": self.merged_prs,
            "landing_results": self.landing_results,
            "repo_before": self.initial_repo_state.to_dict() if self.initial_repo_state else (None if first is None or first.repo_before is None else first.repo_before.to_dict()),
            "repo_after": self.final_repo_state.to_dict() if self.final_repo_state else (None if last is None or last.repo_after is None else last.repo_after.to_dict()),
            "tasks": [
                {
                    **task.to_dict(),
                    "capabilities": self.capability_usage.get(
                        task.task_id,
                        {
                            "task_id": task.task_id,
                            "status": "not-collected",
                            "requested": [],
                            "capabilities": [],
                        },
                    ),
                }
                for task in self.tasks
            ],
            "open_wave_prs": self.open_wave_prs,
            "readiness": self.readiness,
            "report_error": self.report_error,
            "next_command": self.next_command,
        }


# --- selection ------------------------------------------------------------------------------------------------------------------


def _task_sort_key(task_id: str) -> tuple[int, int, str]:
    return (0, int(task_id), task_id) if task_id.isdigit() else (1, 0, task_id)


def _actionable_source_reason(state: dict[str, Any], reason: str) -> str:
    """Turn an internal source refusal into a plain reason plus a safe next action."""
    if reason == "source synchronization incomplete":
        return "GitHub issue eligibility was not fully synchronized; next: rerun stagemesh init, then rerun stagemesh run-window"
    if reason == "source unavailable":
        detail = state.get("source_unavailable")
        if not isinstance(detail, str) or not detail:
            detail = "GitHub task source unavailable"
        return f"{detail}; next: rerun stagemesh run-window after the source is available"
    if reason == "source closed" or str(state.get("state", "")).upper() == "CLOSED":
        return "GitHub issue is closed"
    if reason == "source contract declares BLOCKED":
        detail = declared_block_detail(str(state.get("objective") or ""))
        return f"{reason} {detail}" if detail else reason
    if reason != "source no longer eligible":
        return reason

    detail = state.get("eligibility_reason") or state.get("retirement_reason")
    detail = str(detail).strip() if detail else ""
    wrapper = "source no longer eligible ("
    if detail.startswith(wrapper) and detail.endswith(")"):
        detail = detail[len(wrapper) : -1]
    if detail == "source no longer eligible":
        detail = ""
    if detail == "source contract declares BLOCKED":
        return _actionable_source_reason(state, detail)
    if detail.startswith("missing required label(s):"):
        labels = detail.split(":", 1)[1].strip()
        return (
            f"GitHub issue is open but {detail}; next: add {labels} after confirming the issue is executable, "
            "or rerun stagemesh init with an authenticated GitHub CLI to classify issues without a StageMesh admission label"
        )
    if detail.startswith("has excluded label(s):"):
        return f"GitHub issue {detail}; next: remove the excluded label only when the issue should be worked, then rerun stagemesh init"
    if detail.startswith("blocked by label:"):
        return f"GitHub issue is intentionally {detail}; next: remove the blocking label only when the issue is ready, then rerun stagemesh init"
    if "objective root" in detail:
        return "GitHub issue is an objective root, not an executable task; next: create or select executable child issues"
    if detail.startswith("source validation failed:"):
        return f"GitHub issue {detail}; next: correct its labels or dependencies, then rerun stagemesh init"
    if detail:
        return f"GitHub issue is open but not eligible: {detail}; next: correct the issue or task-source selector, then rerun stagemesh init"
    return (
        "GitHub issue is open but outside the configured task-source policy; next: inspect its labels and the task-source selector, "
        "correct them, then rerun stagemesh init"
    )


def _task_source_reason(store: Store, task: Any, reason: str) -> str:
    source, source_id = task["source"], task["source_id"]
    if source != "github" or source_id is None:
        return reason
    return _actionable_source_reason(store.source_state(str(source), str(source_id)), reason)


def _retained_stage_block(store: Store, task_id: str) -> str | None:
    if retained_stage_identity(store, task_id) is None:
        return "waiting for provider capacity; no eligible retained deterministic stage"
    return None


def allow_retained_stages(store: Store, project: Path, options: WindowOptions, checks: list[Check]) -> bool:
    """Relax only the temporary provider check and only when a retained stage is eligible."""
    capacity = next((check for check in checks if check.provider_readiness == "temporary_capacity"), None)
    if capacity is None:
        return False
    retained, _ = select_tasks(
        store, attempted=set(), limit=1, only=options.tasks, project=project,
        required_label=options.required_label, planning_block=lambda task_id: _retained_stage_block(store, task_id),
    )
    if not retained or capacity.provider_retry_at is None or not capacity.provider_retry_at > time.time():
        return False
    checks[checks.index(capacity)] = replace(
        capacity, fatal=False, detail=capacity.detail + "; only retained validation and integration may run",
    )
    return True


def select_tasks(
    store: Store, *, attempted: set[str], limit: int, only: list[str] | None = None, fingerprint: str | None = None,
    project: Path | None = None, compatible_with: list[str] | None = None, required_label: str | None = None,
    materialize_contracts: bool = False,
    planning_block: Callable[[str], str | None] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Up to `limit` runnable tasks (oldest first) and why the others were left alone.

    Runnable means: OPEN, not DONE, eligible to the scheduler (so not blocked, parked, source-closed, waiting on a dependency or an
    objective root) and with no active claim or running execution. A BLOCKED task is picked only when it is blocked for a recoverable
    operational reason and the runtime or configuration changed since (`fingerprint`, see `block_kinds`); every other block stays blocked
    and is reported with its kind and cause. When `compatible_with` is supplied,
    reserve those tasks' contracts and pick mutually compatible work; conflicts
    remain queued and do not consume the selection limit.
    """
    scheduler = Scheduler(store)
    skipped: dict[str, str] = {}
    candidates = only if only is not None else [str(row["id"]) for row in store.tasks()]
    picked: list[str] = []
    if compatible_with is not None and project is None:
        raise ValueError("conflict-aware selection requires a project")
    if materialize_contracts and project is None:
        raise ValueError("contract materialization requires a project")
    contracts = {task_id: load_wave_contract(store, project, task_id) for task_id in (compatible_with or [])}
    workload_report = None

    def admit(task_id: str) -> bool:
        nonlocal workload_report
        if project is not None:
            # A read-only selection can classify its tasks against one verified
            # snapshot. Live contract creation still rechecks current inputs.
            if not materialize_contracts and workload_report is None:
                workload_report = preflight_workload(project, store)
            state = contract_state(store, project, task_id, auto_plan=True, workload_report=workload_report)
            if state.startswith("unplannable:"):
                skipped[task_id] = state.removeprefix("unplannable:")
                return False
        if planning_block is not None and (reason := planning_block(task_id)) is not None:
            skipped[task_id] = reason
            return False
        if materialize_contracts:
            state = contract_state(store, project, task_id, auto_plan=True)
            if state == "needs_auto_plan":
                try:
                    create_contract(store, project, task_id)
                except AutoPlanError as exc:
                    skipped[task_id] = f"auto_plan_failed: {exc.message}; next: {exc.next_action}"
                    return False
        if compatible_with is not None or materialize_contracts:
            try:
                contract = load_wave_contract(store, project, task_id)
            except ContractError as exc:
                skipped[task_id] = f"invalid_contract: {exc}"
                return False
            if compatible_with is not None:
                for other_id, other in contracts.items():
                    conflict = contract_conflict(contract, other)
                    if conflict is not None:
                        skipped[task_id] = f"waiting for compatible slot: conflicts with task {other_id} ({conflict})"
                        return False
                contracts[task_id] = contract
        picked.append(task_id)
        return True

    for task_id in sorted(dict.fromkeys(candidates), key=_task_sort_key):
        if task_id in attempted:
            continue
        task = store.get_task(task_id)
        if task is None:
            source_state = store.source_state("github", task_id)
            source_reason = source_state.get("eligibility_reason") if source_state else None
            skipped[task_id] = (
                f"GitHub issue is not runnable: {source_reason}"
                if source_reason
                else "no such task"
            )
            continue
        if task["status"] == TaskStatus.DONE or task["stage"] == Stage.DONE:
            continue  # finished work is not news
        if outside_label_selector(store, task, required_label):
            from .selection_scope import task_problem
            skipped[task_id] = task_problem(store, task) or f"outside label selector {required_label!r}"
            continue
        if task["status"] == TaskStatus.BLOCKED:
            external = scheduler.decision(task_id).reason  # "blocked" unless the work itself is gone (source closed, objective root, ...)
            if external != "blocked":
                skipped[task_id] = _task_source_reason(store, task, external)
                continue
            info = classify_block(store, task_id)
            refusal = None if fingerprint is None else reentry_refusal(store, task_id, fingerprint)
            if info is not None and refusal is None:
                reason = skip_reason(store, task_id)  # claims, running executions, objective roots still apply
                if reason is None:
                    if admit(task_id) and len(picked) >= limit:
                        break
                else:
                    skipped[task_id] = reason
            elif info is not None:
                skipped[task_id] = f"{info.kind.value}: {info.reason[:300]}" + (f" [{refusal}]" if info.kind.value.endswith("OPERATIONAL") else "")
            else:
                skipped[task_id] = "blocked with no recorded cause: not picked automatically (retry it deliberately)"
            continue
        if task["status"] != TaskStatus.OPEN:
            # Parked tasks are never picked. They are only named when the caller asked for them.
            if only is not None:
                skipped[task_id] = f"{str(task['status']).lower()}: not picked automatically (retry it deliberately)"
            continue
        decision = scheduler.decision(task_id)
        reason = None if decision.eligible else decision.reason
        reason = reason or skip_reason(store, task_id)
        if reason is not None:
            skipped[task_id] = _task_source_reason(store, task, reason)
            continue
        if admit(task_id) and len(picked) >= limit:
            break
    return picked, skipped


def progress_key(store: Store, task_id: str) -> tuple[Any, ...]:
    """What a run of the task can change: stage, status, latest candidate, evidence recorded and remediation attempts spent."""
    task = store.get_task(task_id)
    latest = store.latest_candidate(task_id)
    evidence = store.conn.execute("SELECT COUNT(*) FROM evidence WHERE task_id=?", (task_id,)).fetchone()[0]
    remediations = store.conn.execute("SELECT COUNT(*) FROM task_remediations WHERE task_id=?", (task_id,)).fetchone()[0]
    return (
        None if task is None else (str(task["stage"]), str(task["status"])),
        None if latest is None else str(latest["sha"]),
        evidence,
        remediations,
    )


def _meaningful_progress(store: Store, task_id: str, before: Any) -> bool:
    """Stage advance or a resolved failure on a new candidate; activity such as more evidence rows or remediation attempts is not progress."""
    return before is not None and made_progress(before, progress_state(store, task_id))[0]


def continuation(
    store: Store,
    task_id: str,
    used: int,
    limit: int,
    progressed: bool,
    *,
    window_id: str,
    wave_run: int,
    child_steps: int,
    step_limit: int,
) -> dict[str, Any]:
    """Should a task that ran out of steps get another run from its recorded state? Decided by the recovery rules, and audited.

    Nothing is restarted: the next run resumes the stage the task is in, with its candidate, evidence lineage and (when review findings
    are open) the remediation context already in the ledger.
    """
    task = store.get_task(task_id)
    latest = store.latest_candidate(task_id)
    sha = None if latest is None else str(latest["sha"])

    def status(kind: EvidenceKind) -> str | None:
        if sha is None:
            return None
        row = store.conn.execute(
            "SELECT status FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id, sha, kind)
        ).fetchone()
        return None if row is None else str(row["status"])

    open_findings = 0 if sha is None else len(store.open_findings_for_candidate(task_id, sha))
    state = {
        "task_id": task_id,
        "stage": None if task is None else str(task["stage"]),
        "candidate_sha": sha,
        "validation": status(EvidenceKind.VALIDATION),
        "review": status(EvidenceKind.REVIEW),
        "integration": status(EvidenceKind.INTEGRATION),
        "open_findings": open_findings,
        "attempt": used + 1,
        "window_id": window_id,
        "wave_run": wave_run,
        "child_steps": child_steps,
        "step_limit": step_limit,
        "progressed": progressed,
        "continuations_used": used,
        "continuation_limit": limit,
    }
    ctx = RecoveryContext(
        stage=str(state["stage"]),
        failure_category=STEP_BUDGET_EXHAUSTED,
        candidate_sha=sha,
        validation_state=state["validation"],
        review_state=state["review"],
        recovery_attempts=used,
        max_attempts=limit,
    )
    decision = decide(ctx)
    if used >= limit:
        why = f"{used} continuation(s) already used (limit {limit})"
    elif not progressed:
        why = "the run made no progress (same stage, candidate, evidence and remediation count), so another run would repeat it"
    elif decision.action is not RecoveryAction.RETRY_SAME:
        why = decision.reason
    else:
        why = ""
    note = {**state, "continue": not why, "why": why or decision.reason}
    record_audit(store, "task.max_steps_continuation", note)
    return note


# --- preflight ------------------------------------------------------------------------------------------------------------------


_PLANNING_PROVIDER_FIX = "configure distinct authorized REVIEW commands in .stagemesh/config.json before requesting new planning"


def _governed_window_planning_block(
    store: Store, project: Path, config: StageMeshConfig, options: WindowOptions,
    planned_baseline: Callable[[str], str | None],
) -> Callable[[str], str | None] | None:
    if config.governance_profile != "governed-sdd":
        return None
    from .planning_execution import governed_pickup_error, governed_planning_pool
    from .workload_preflight import (
        WorkloadPreflightError,
        preflight_workload,
        require_frozen_workload_selection,
        workload_selection_recorded,
    )

    pool = governed_planning_pool(
        config, unattended=True, live_acceptance="required" if options.strict_live else "skip_failed",
    )

    def blocked(task_id: str) -> str | None:
        # Queue previews are read-only. A fresh configured task is frozen by
        # the runner, which performs task-bound readiness after selection.
        if not workload_selection_recorded(store, task_id) and preflight_workload(project, store).get("configured"):
            return None
        try:
            require_frozen_workload_selection(project, store, task_id)
        except WorkloadPreflightError as exc:
            return f"{exc.code}: {exc}"
        error = governed_pickup_error(store, project, task_id, config, pool, planned_baseline(task_id))
        return f"{error}; next: {_PLANNING_PROVIDER_FIX}" if error is not None else None

    return blocked


def _window_provider_pool(config: StageMeshConfig, *, strict_live: bool) -> ProviderPool:
    from .provider_pool import ProviderPool, configured_stage_pools
    from .providers import adapters_from_config

    adapters = adapters_from_config(config, unattended=True)
    priorities = {name: spec.priority for name, spec in config.provider_specs.items() if spec.priority is not None}
    pools = configured_stage_pools(config, adapters, priorities=priorities)
    return ProviderPool(
        adapters, pools, project=config.project, require_independent=config.require_independent_review,
        cooldown_seconds=config.provider_failure_cooldown_seconds, policy=config.provider_selection_policy,
        weights=config.provider_weights, priorities=priorities, require_live_acceptance=True,
        block_unproven=strict_live, live_acceptance_ttl_seconds=config.live_acceptance_ttl_seconds,
        allow_same_provider_model_independence=config.allow_same_provider_model_independence,
    )


def _approved_implementation_block(
    store: Store, project: Path, pool: ProviderPool, task_id: str, baseline_sha: str | None,
) -> str | None:
    from .provider_pool import IMPLEMENT, approved_implementation_work, describe_verdicts
    from .workload_preflight import WorkloadPreflightError

    if not approved_implementation_work(store, project, task_id, baseline_sha=baseline_sha):
        return "independent review unavailable; only already-approved implementation and its validation can run"
    task = store.get_task(task_id)
    if task is not None and task["stage"] == Stage.VALIDATE:
        return None
    try:
        verdicts = pool.evaluate(store, IMPLEMENT, task_id)
    except WorkloadPreflightError as exc:
        return f"{exc.code}: {exc}"
    if not any(verdict.eligible for verdict in verdicts):
        return "no implementation provider is available for this task; IMPLEMENT pool: " + describe_verdicts(verdicts)
    return None


def provider_pool_check(
    store: Store, config: StageMeshConfig, *, strict_live: bool, options: WindowOptions | None = None,
    base_ref: str | None = None,
) -> Check:
    """Check configured implementation and independent review capacity without starting providers."""
    from .planning_execution import governed_planning_error, planning_role_error
    from .provider_pool import IMPLEMENT, REVIEW

    try:
        pool = _window_provider_pool(config, strict_live=strict_live)
        ok, message, impl, review = pool.preflight(store)
        implementation_available = any(verdict.eligible for verdict in impl)
        approved_only = not ok and options is not None and (implementation_available or bool(options.providers))
        if approved_only and implementation_available and options is not None:
            approved, _ = planned_selection(
                store, replace(options, max_tasks=1), config.project,
                config=config, base_ref=base_ref, implementation_only=True, implementation_pool=pool,
            )
            if approved:
                return Check(
                    "providers", True,
                    "implementation available for approved tasks; independent review remains pending",
                    provider_readiness="implementation_only",
                    approved_implementation_only=True,
                )
        retry_at = pool.preflight_capacity_retry_at(store, impl, review) if not ok else None
        planning_error = (
            governed_planning_error(store, config, pool=pool)
            if config.governance_profile == "governed-sdd" else planning_role_error(config, list(pool.adapters.values()))
        )
    except Exception as exc:  # noqa: BLE001 - a broken provider setup is a refusal with its reason, not a traceback
        return Check("providers", False, f"provider setup is invalid: {type(exc).__name__}: {exc}",
                     fix="stagemesh config", provider_readiness="blocked")
    if not ok:
        return Check("providers", False, message, fix="stagemesh capacity",
                     provider_readiness="temporary_capacity" if retry_at is not None else "blocked",
                     provider_retry_at=retry_at, approved_implementation_only=approved_only)
    if planning_error is not None:
        # Accountably approved pickup can use its frozen receipts without either planning provider.
        return Check(
            "planning_roles", False, str(planning_error), fatal=False,
            fix=_PLANNING_PROVIDER_FIX,
        )
    cooling = [v.provider for v in impl + review if not v.eligible and "cooldown" in v.reason]
    detail = (
        "implementation and independent review are both available; "
        f"IMPLEMENT pool: {', '.join(pool.pool(IMPLEMENT))}; REVIEW pool: {', '.join(pool.pool(REVIEW))}"
    )
    if cooling:
        detail += f"; cooling down (the others carry the work): {', '.join(sorted(set(cooling)))}"
    return Check("providers", True, detail, provider_readiness="ready")


_DEFAULT_PROVIDER_CHECK = provider_pool_check


def _check_window_providers(
    check: Callable[..., Check], store: Store, config: StageMeshConfig, options: WindowOptions, base_ref: str,
) -> Check:
    if check is _DEFAULT_PROVIDER_CHECK:
        return check(store, config, strict_live=options.strict_live, options=options, base_ref=base_ref)
    return check(store, config, strict_live=options.strict_live)


def _refresh_window_provider_checks(
    store: Store, project: Path, config: StageMeshConfig, options: WindowOptions, base_ref: str,
    checks: list[Check], provider_check: Callable[..., Check], *, pending_delivery: bool,
    deadline: float, should_stop: Callable[[], bool], clock: Callable[[], float],
) -> None:
    """Refresh due provider evidence only for an admitted live window and its pools."""
    if provider_check is not provider_pool_check or any(
        check.name != "providers" and check.fatal and not check.ok for check in checks
    ):
        return
    from .provider_acceptance import refresh_expired_quota_checks
    from .provider_pool import IMPLEMENT, REVIEW

    try:
        # Check for a task before provider readiness: a due provider probe may
        # be what makes planning or implementation possible.
        if options.scope_id or not pending_delivery:
            runnable, _ = planned_selection(store, replace(options, max_tasks=1), project)
            if not runnable:
                return
        pool = _window_provider_pool(config, strict_live=options.strict_live)
        enabled = set(pool.pool(IMPLEMENT)) | set(pool.pool(REVIEW))
        if options.providers:
            enabled.intersection_update(options.providers)
        refresh_expired_quota_checks(
            store, project, [adapter for name, adapter in pool.adapters.items() if name in enabled],
            deadline=deadline, should_stop=should_stop, clock=clock,
        )
        refreshed = _check_window_providers(provider_check, store, config, options, base_ref)
    except Exception as exc:  # noqa: BLE001 - provider recheck failure is a typed preflight result
        refreshed = Check("providers", False, f"provider recheck unavailable: {type(exc).__name__}",
                          fix="stagemesh capacity", provider_readiness="blocked")
    checks[:] = [refreshed if check.name in {"providers", "planning_roles"} else check for check in checks]


def _remote_baseline(project: Path, base_ref: str, *, plan: bool) -> str | None:
    """Read one remote branch, or fetch it into its tracking ref in a live window."""
    branch = base_ref.removeprefix("refs/heads/")
    args = (
        ("ls-remote", "--exit-code", "--refs", "origin", base_ref)
        if plan else
        ("fetch", "--no-tags", "--no-prune", "--no-auto-gc", "--no-recurse-submodules",
         "origin", f"+{base_ref}:refs/remotes/origin/{branch}")
    )
    result = subprocess.run(
        ["git", *args], cwd=project, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=30, check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
    )
    if result.returncode:
        return None
    if not plan:
        return GitFacts(project).resolve(f"refs/remotes/origin/{branch}")
    fields = result.stdout.split()
    if len(fields) == 2 and fields[1] == base_ref and re.fullmatch(r"[a-f0-9]{40}", fields[0]):
        return fields[0]
    return None


def check_pr_window_baseline(
    store: Store, project: Path, base_ref: str, *, plan: bool,
    startup_recoveries: list[dict[str, Any]] | None = None,
) -> Check:
    """Verify a live upstream tip before source sync can use the local integration branch."""
    branch = base_ref.removeprefix("refs/heads/")
    access_hint = f"verify Git access to origin/{branch}, then rerun the window"
    git = GitFacts(project)
    try:
        if git.git.run("symbolic-ref", "-q", "HEAD", check=False).stdout.strip() != base_ref:
            return Check("repo", False, f"the checkout must be on {base_ref}", fix=f"git switch {branch}")
        remote = _remote_baseline(project, base_ref, plan=plan)
        if remote is None:
            return Check("repo", False, f"could not verify live origin/{branch}", fix=access_hint)
        local = git.resolve(base_ref)
        if local == remote:
            return Check("repo", True, f"{branch} matches live origin/{branch} at {remote}", revision=remote)
        if plan:
            return Check(
                "repo", False,
                f"{branch} differs from live origin/{branch} at {remote}; a preview cannot refresh the checkout",
                fix="a live PR-only window can fast-forward a clean checkout",
            )
        # The normal preflight recovery must happen before a behind checkout can move.
        recovered = _recover_dead_executions(store, queue_control_report(store)["active_executions"])
        if startup_recoveries is not None:
            startup_recoveries.extend(recovered)
        return _fast_forward_window_baseline(store, git, base_ref, local, remote)
    except subprocess.TimeoutExpired:
        return Check("repo", False, f"timed out verifying live origin/{branch}", fix=access_hint)
    except (GitError, IntegrationLockTimeout, OSError, sqlite3.Error):
        return Check("repo", False, f"could not verify or refresh {branch} safely", fix="run stagemesh doctor and inspect the checkout")


def _fast_forward_window_baseline(store: Store, git: GitFacts, base_ref: str, local: str | None, remote: str) -> Check:
    branch = base_ref.removeprefix("refs/heads/")
    with IntegrationLock(git.path / ".stagemesh" / "integration.lock", timeout_seconds=5).hold("window-baseline"), store.conn:
        # Serialize the checkout update with claims and with StageMesh integration.
        store.conn.execute("BEGIN IMMEDIATE")
        if QueueStopControl(store).blocks_admission():
            return Check("repo", False, "queue admission is paused; checkout left unchanged", fix="stagemesh queue-control resume")
        if store.conn.execute("SELECT 1 FROM claims WHERE active=1 LIMIT 1").fetchone() or any(store.running_executions()):
            return Check("repo", False, "active StageMesh work owns the checkout", fix="let the active execution finish, then rerun")
        current = git.git.run("symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
        if current != base_ref or git.resolve(base_ref) != local:
            return Check("repo", False, "the checkout changed during refresh", fix="verify the checkout and rerun the window")
        if not local or not git.is_ancestor(local, remote):
            return Check(
                "repo", False, f"{branch} cannot fast-forward to live origin/{branch} at {remote}",
                fix="preserve local commits and restore an aligned integration checkout before rerunning",
            )
        status = git.git.run(
            "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal", "-z", encoding="utf-8",
        ).stdout
        # StageMesh creates untracked runtime files even in projects that do not ignore .stagemesh.
        if any(entry and not entry.startswith("?? .stagemesh/") for entry in status.split("\0")):
            return Check(
                "repo", False, "the integration checkout has local changes",
                fix="preserve the local changes on a separate branch or worktree, then rerun",
            )
        updated = git.git.run("merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", remote, check=False)
        if updated.returncode or git.resolve("HEAD") != remote:
            return Check("repo", False, f"could not fast-forward {branch} to {remote}", fix="inspect the checkout and rerun")
    return Check(
        "repo", True, f"fast-forwarded {branch} from {local} to live origin/{branch} at {remote}", revision=remote,
    )


def repository_preflight_checks(
    *,
    integration_mode: str,
    base_ref: str,
    state: Any | None,
    current_ref: str | None = None,
    check_checkout: bool = False,
    live_baseline: Check | None = None,
) -> list[Check]:
    """Static repository checks shared by `init` and the default run window."""
    if integration_mode != INTEGRATION_PR:
        return []
    if not base_ref.startswith("refs/heads/"):
        return [
            Check(
                "checkout",
                False,
                f"PR mode needs the integration branch to be a local branch (refs/heads/...), got {base_ref}",
                fix="check out the integration branch or set integration_ref in .stagemesh/config.json",
            )
        ]
    checks: list[Check] = []
    if check_checkout:
        checks.append(
            Check(
                "checkout",
                current_ref == base_ref,
                f"the project checkout is on {current_ref or 'a detached HEAD'}"
                + (
                    f", not {base_ref}: task branches start from the checked-out commit, so PRs would carry its unmerged commits"
                    if current_ref != base_ref
                    else f" ({base_ref})"
                ),
                fix=f"git switch {base_ref.removeprefix('refs/heads/')}",
            )
        )
    if live_baseline is not None:
        if live_baseline.ok and (state is None or state.main_sha != live_baseline.revision):
            checks.append(Check("repo", False, "the integration branch moved after baseline verification", fix="rerun the window"))
        else:
            checks.append(live_baseline)
    elif state is None:
        checks.append(Check("repo", False, f"cannot read local {base_ref} against origin", fix="git fetch origin"))
    elif not state.main_sha or not state.origin_sha or state.relation not in {"in_sync", "ahead", "behind", "diverged"}:
        checks.append(
            Check(
                "repo",
                False,
                f"cannot compare local {state.main_ref} with origin because one or both refs are missing",
                fix="configure origin, fetch it, and ensure the integration branch exists locally and remotely",
            )
        )
    elif state.relation in ("ahead", "diverged"):
        pull_note = "; git pull cannot remove local-only commits" if state.relation == "ahead" else ""
        checks.append(
            Check(
                "repo",
                False,
                f"local {state.main_ref} is {state.relation} origin (ahead {state.ahead}, behind {state.behind}); "
                f"PR mode requires an exact match{pull_note}",
                fix=(
                    "preserve the local commit and any dirty work on a feature branch/PR, then restore local main "
                    "to origin/main; StageMesh will not push or reset unreviewed work automatically"
                ),
            )
        )
    else:
        checks.append(
            Check(
                "repo",
                True,
                f"local {state.main_ref} vs origin: {state.relation} (ahead {state.ahead}, behind {state.behind})"
                + ("; consider git pull --ff-only" if state.behind else ""),
                fatal=False,
            )
        )
    return checks


def _recover_dead_executions(store: Store, executions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tasks = sorted({row["task_id"] for row in executions if row["process_state"] == "DEAD"})
    return [{"task_id": task_id, **action.to_dict()} for task_id in tasks for action in recover_stale(store, task_id)]


def preflight(
    store: Store,
    project: Path,
    config: StageMeshConfig,
    options: WindowOptions,
    *,
    base_ref: str,
    runtime: RuntimeFreshness | None = None,
    provider_check: Callable[..., Check] = provider_pool_check,
    repo_state: Callable[[], Any] | None = None,
    recover: bool = True,
    checkout_ref: Callable[[], str | None] | None = None,
    live_baseline: Check | None = None,
    startup_recoveries: list[dict[str, Any]] | None = None,
) -> tuple[list[Check], list[dict[str, Any]]]:
    """Everything that must be true before unattended work starts. Returns (checks, executions auto-recovered)."""
    checks: list[Check] = []
    if options.auto_merge_ff:
        valid = (options.integration_mode == INTEGRATION_PR and options.open_prs and options.concurrency >= 1
                 and bool(options.required_checks) and config.require_independent_review
                 and options.merge_policy in {"hosted", "stagemesh"}
                 and (options.merge_policy != "stagemesh" or (type(options.check_app_id) is int and options.check_app_id > 0)))
        checks.append(Check("auto_merge_ff", valid, f"{options.merge_policy} parallel development with serialized exact-candidate landing and named hosted checks" if valid else "automatic merging requires PR mode, positive concurrency, PR publishing, independent review, named checks and a trusted check app for stagemesh mode"))
    recovered = list(startup_recoveries or ())

    fresh = runtime or check_runtime(project)
    if fresh.stale:
        detail = f"installed CLI is stale: it lacks {', '.join(fresh.missing_from_installed)}"
        fix = fresh.refresh_command or "python scripts/bootstrap_stagemesh.py --no-queue-config"
        checks.append(Check("runtime", options.allow_stale_runtime, detail + (" (allowed by --allow-stale-runtime)" if options.allow_stale_runtime else ""), fix=fix))
    else:
        checks.append(Check("runtime", True, "installed CLI has every command in source"))

    try:
        integrity = str(store.conn.execute("PRAGMA quick_check").fetchone()[0])
    except Exception as exc:  # noqa: BLE001
        integrity = f"{type(exc).__name__}: {exc}"
    checks.append(Check("ledger", integrity == "ok", "ledger integrity check passed" if integrity == "ok" else f"ledger integrity check failed: {integrity}",
                        fix="restore .stagemesh/stagemesh.sqlite3 from a backup; do not edit it by hand"))

    control = queue_control_report(store)
    checks.append(
        Check("queue", control["state"] == "running", f"queue admission is {control['state']}",
              fix="stagemesh queue-control resume" if control["state"] != "running" else "")
    )

    # Stale executions: DEAD ones are recovered (provably safe); LIVE and UNKNOWN ones fail closed.
    if recover:
        recovered.extend(_recover_dead_executions(store, control["active_executions"]))
    still = [e for e in queue_control_report(store)["active_executions"]]
    if still:
        lines = []
        for e in still:
            if e["process_state"] == "UNKNOWN":
                lines.append(
                    f"execution {e['id']} (task {e['task_id']}) has an unknown process identity; if you have checked it is dead run: "
                    f"stagemesh recover-stale --task {e['task_id']} --release-unknown --execution {e['id']} --reason '<what you checked>'"
                )
            else:
                lines.append(f"execution {e['id']} (task {e['task_id']}) is {e['process_state']}: wait for it or stop it, then rerun")
        checks.append(Check("executions", False, "; ".join(lines), fix="stagemesh doctor"))
    else:
        checks.append(Check("executions", True, f"no running executions ({len(recovered)} dead one(s) recovered)" if recovered else "no running executions"))
    claims = int(store.conn.execute("SELECT COUNT(*) FROM claims WHERE active=1").fetchone()[0])
    checks.append(Check("claims", claims == 0, "no active claims" if claims == 0 else f"{claims} active claim(s) with nothing running",
                        fix="stagemesh doctor; stagemesh recover-stale --task <id>"))

    checks.extend(
        repository_preflight_checks(
            integration_mode=options.integration_mode,
            base_ref=base_ref,
            state=repo_state() if options.integration_mode == INTEGRATION_PR and repo_state is not None else None,
            current_ref=checkout_ref() if options.integration_mode == INTEGRATION_PR and checkout_ref is not None else None,
            check_checkout=checkout_ref is not None,
            live_baseline=live_baseline,
        )
    )
    workload = preflight_workload(project, store)
    workload_ok = bool(workload.get("ok"))
    if workload.get("configured"):
        detail = (
            f"immutable workload admitted at {workload.get('base_revision')}; "
            f"counts={json.dumps(workload.get('counts'), sort_keys=True)}"
            if workload_ok
            else f"immutable workload blocked: {json.dumps(workload.get('errors'), sort_keys=True)}"
        )
        checks.append(
            Check(
                "workload_preflight",
                workload_ok,
                detail,
                fix="stagemesh workload-preflight --json" if not workload_ok else "",
            )
        )
    if workload_ok:
        checks.append(_check_window_providers(provider_check, store, config, options, base_ref))
    else:
        checks.append(
            Check(
                "providers",
                False,
                "provider readiness was not refreshed because workload admission failed",
                fix="stagemesh workload-preflight --json",
            )
        )

    path = options.report_path
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"status": "running"}), encoding="utf-8")
            checks.append(Check("report", True, f"report will be written to {path}"))
        except OSError as exc:
            checks.append(Check("report", False, f"cannot write the report to {path}: {exc}", fix="choose a writable --report path"))
    return checks, recovered


# --- the window -----------------------------------------------------------------------------------------------------------------


def _task_source_still_actionable(store: Store | None, task_id: str) -> bool:
    """Do not prescribe work for a GitHub issue that closed during the window."""
    if store is None:
        return True
    task = store.get_task(task_id)
    if task is None or task["source"] != "github" or task["source_id"] is None:
        return True
    state = store.source_state("github", str(task["source_id"]))
    return str(state.get("state", "")).upper() != "CLOSED"


_HUMAN_DECISION_PREFIX = f"{BlockKind.HUMAN_DECISION.value}:"
_HUMAN_DECISION_ACTION = "stagemesh doctor  # tasks {} need a design decision"
_EXTERNAL_EVIDENCE_ACTION = "stagemesh doctor  # tasks {} are waiting for external evidence; implementation will not be rerun"
_UNEXPLAINED_BLOCK_ACTION = "stagemesh doctor  # selected-scope task(s) {} are blocked without a recoverable recorded cause"
_SOURCE_BLOCK_ACTION = "selected task(s) {} are held by their GitHub issue contracts; see the declared reasons above"


def next_command(report: WindowReport, store: Store | None = None) -> str:
    if report.options.auto_merge_ff and report.stop_reason:
        return "stagemesh doctor  # fast-forward delivery stopped; published work is retained"
    """The one thing an operator should do next, from what the window found."""
    failed = [check for check in report.preflight if not check.ok and check.fatal]
    if report.refused and failed:
        return failed[0].fix or "stagemesh doctor"
    if report.report_error:
        return "stagemesh doctor  # the report could not be written; fix the --report path and rerun"
    reason = (report.stop_reason or "").lower()
    if report.no_progress_reason:
        return (
            "stagemesh doctor  # every attempted task made no progress; after provider health is ready, rerun exactly: "
            + _resume_command(report.options)
        )
    if "main moved" in reason or "orphan" in reason or "cleanup" in reason or "infrastructure" in reason:
        return "stagemesh doctor  # a shared fault stopped the window: inspect it before running again"
    prs = [t for t in report.tasks if getattr(t, "ready_for_merge", False)]
    if prs or report.open_wave_prs:
        return "review and merge the open wave PRs oldest first (normal merge commit), then run the window again"
    actionable = [
        task for task in report.tasks if _task_source_still_actionable(store, task.task_id)
    ]
    legacy_browser_ready = [
        task.task_id
        for task in actionable
        if task.outcome == "blocked_needs_decision"
        and store is not None
        and (info := classify_block(store, task.task_id)) is not None
        and info.kind is BlockKind.RECOVERABLE_OPERATIONAL
        and info.failure_code == "browser_evidence_decision_required"
    ]
    if legacy_browser_ready:
        return (
            _resume_command(report.options)
            + "  # verified browser captures will continue to independent review; no operator decision is required"
        )
    decisions = [
        task
        for task in actionable
        if task.outcome == "blocked_needs_decision"
        and (
            store is None
            or (info := classify_block(store, task.task_id)) is None
            or info.kind is BlockKind.HUMAN_DECISION
        )
    ]
    if decisions:
        return _HUMAN_DECISION_ACTION.format(", ".join(t.task_id for t in decisions))
    planning_decisions = [
        t.task_id
        for t in actionable
        if t.stop_reason == "REFUSED:planning_gate"
        and "independent planning challenge requires a human decision" in t.reason
    ]
    if planning_decisions:
        guidance = (
            "operator decision required for task(s) "
            + ", ".join(planning_decisions)
            + "; review the decisions above and record their answers or corrected context in the governing task/spec"
        )
        return guidance + "; current-protocol decisions require a revised frozen plan and are not re-rolled"
    planning_revisions = [
        t.task_id
        for t in actionable
        if t.stop_reason == "REFUSED:planning_gate"
        and "independent planning challenge requires the spec to be revised" in t.reason
    ]
    if planning_revisions:
        paths = ", ".join(
            f".stagemesh/planning/{task_id}.challenge.json"
            for task_id in planning_revisions
        )
        return (
            "planning revision still required for task(s) "
            + ", ".join(planning_revisions)
            + "; the bounded automatic planner revision limit was reached; review "
            + paths
            + " and revise the governing task/spec before rerunning"
        )
    approvals = [t.task_id for t in actionable if t.stop_reason == "REFUSED:approval_missing"]
    if len(approvals) == 1:
        return (
            f"operator approval required for task {approvals[0]}; review the frozen plan, then run: "
            f"stagemesh approve-planning --task {approvals[0]}"
        )
    if approvals:
        return "review and approve each frozen plan: " + ", ".join(
            f"stagemesh approve-planning --task {task_id}" for task_id in approvals
        )
    for check in report.preflight:
        if check.name == "planning_roles" and any(
            task.stop_reason == "REFUSED:planning_execution" and check.detail in task.reason for task in actionable
        ):
            return check.fix
    if any(t.stop_reason == "WAITING_FOR_CAPACITY" for t in actionable):
        return "stagemesh capacity"
    if any(t.resumable for t in actionable):
        return _resume_command(report.options) + "  # unfinished tasks resume where they stopped"
    attempted_external_evidence_blocks = [
        task.task_id
        for task in actionable
        if task.outcome == "blocked"
        and task.reason.startswith("BLOCKED_EXTERNAL_DEPENDENCY:")
    ]
    persisted_external_evidence_blocks = [
        task_id
        for task_id, left_alone in report.not_selected.items()
        if left_alone.startswith("BLOCKED_EXTERNAL_DEPENDENCY:")
    ]
    external_evidence_blocks = sorted(
        dict.fromkeys(attempted_external_evidence_blocks + persisted_external_evidence_blocks),
        key=_task_sort_key,
    )
    if len(external_evidence_blocks) == 1:
        task_id = external_evidence_blocks[0]
        return (
            f"stagemesh diagnose --task {task_id}  # existing candidate is waiting for external evidence; "
            "implementation will not be rerun"
        )
    if external_evidence_blocks:
        return _EXTERNAL_EVIDENCE_ACTION.format(", ".join(external_evidence_blocks))
    unexplained_blocks = [
        task_id
        for task_id, left_alone in report.not_selected.items()
        if left_alone.startswith("blocked with no recorded cause")
    ]
    if unexplained_blocks:
        return _UNEXPLAINED_BLOCK_ACTION.format(", ".join(sorted(unexplained_blocks, key=_task_sort_key)))
    actions = {
        reason.split("; next: ", 1)[1]
        for reason in report.not_selected.values()
        if "; next: " in reason
    }
    if len(actions) == 1:
        return actions.pop()
    if actions:
        return "review the left-alone reasons above and complete each listed next action"
    source_blocks = [
        task_id for task_id, reason in report.not_selected.items()
        if reason.startswith("source contract declares BLOCKED")
    ]
    if source_blocks:
        return _SOURCE_BLOCK_ACTION.format(", ".join(sorted(source_blocks, key=_task_sort_key)))
    held_decisions = [
        task_id for task_id, reason in report.not_selected.items()
        if reason.startswith(_HUMAN_DECISION_PREFIX) and _task_source_still_actionable(store, task_id)
    ]
    if held_decisions:
        return _HUMAN_DECISION_ACTION.format(", ".join(sorted(held_decisions, key=_task_sort_key)))
    return "nothing to do: no eligible work left"


def _resume_command(options: WindowOptions) -> str:
    argv = _resume_argv(options)
    if options.required_label and "--resume-scope" in argv:
        index = argv.index("--resume-scope")
        del argv[index : index + 2]
        argv.append(f"--label={options.required_label}")
    return shlex.join(argv)


def _resume_argv(options: WindowOptions) -> list[str]:
    argv = [
        "stagemesh",
        "run-window",
        "--duration",
        f"{options.duration_seconds:g}s",
        "--concurrency",
        str(options.concurrency),
        "--max-steps-per-task",
        str(options.max_steps_per_task),
        "--max-tasks",
        str(options.max_tasks),
        "--integration",
        options.integration_mode,
        "--verification-concurrency",
        str(options.verification_concurrency),
        "--ci-mode",
        options.ci_mode,
    ]
    if options.tasks:
        argv.extend(("--tasks", ",".join(options.tasks)))
    if options.providers:
        argv.extend(("--providers", ",".join(options.providers)))
    if options.scope_id and options.scope_id != "preview":
        argv.extend(("--resume-scope", options.scope_id))
    elif options.required_label:
        argv.extend(("--label", options.required_label))
    if not options.open_prs:
        argv.append("--no-pr")
    if options.draft_prs:
        argv.append("--draft-pr")
    if not options.advance_baselines:
        argv.append("--no-advance-baselines")
    if options.strict_live:
        argv.append("--strict-live")
    if options.auto_merge_ff:
        argv.extend(("--merge-policy", options.merge_policy))
        if options.required_checks:
            argv.extend(("--required-checks", ",".join(options.required_checks)))
    else:
        argv.append("--pr-only")
    return argv


def _landing_order(store: Store, records: list[TaskRecord], hooks: WaveHooks) -> list[TaskRecord]:
    """Require a complete owned prefix, including after an interrupted publication."""
    ordered = ordered_candidate_records(records, hooks.is_ancestor)
    covered = {record.task_id: record.integrated_candidate for record in ordered}
    if not ordered:
        return ordered
    base = hooks.main_sha() or hooks.target_sha()
    rows = store.conn.execute(
        "SELECT DISTINCT task_id, candidate_sha FROM evidence WHERE kind=? AND status=?",
        (EvidenceKind.INTEGRATION, EvidenceStatus.PASSED),
    )
    for row in rows:
        task_id, sha = str(row["task_id"]), str(row["candidate_sha"])
        current = covered.get(task_id)
        if current and (sha == current or hooks.is_ancestor(sha, current)):
            continue
        if not any(hooks.is_ancestor(sha, record.integrated_candidate) for record in ordered):
            continue
        if base and hooks.is_ancestor(sha, base):
            continue
        raise RuntimeError(f"candidate contains unlanded task {task_id} ({sha[:12]}) without its own pending PR; recover ancestor publication first")
    return ordered


def run_window(
    store: Store,
    project: Path,
    config: StageMeshConfig,
    options: WindowOptions,
    hooks: WaveHooks,
    *,
    base_ref: str,
    staging_ref: str | None = None,
    runtime: RuntimeFreshness | None = None,
    list_prs: PrLister | None = gh_open_wave_prs,
    provider_check: Callable[..., Check] = provider_pool_check,
    prepare_staging: Callable[[], object] | None = None,
    checkout_ref: Callable[[], str | None] | None = None,
    live_baseline: Check | None = None,
    startup_recoveries: list[dict[str, Any]] | None = None,
    clock: Callable[[], float] = time.time,
    merge_pr: Callable[[Any, float], dict[str, Any]] | None = None,
    merge_setup_error: str | None = None,
    on_merged: Callable[[str], None] | None = None,
    follow_up_scheduler: Any = None,
    repository: str | None = None,
) -> WindowReport:
    local = options.integration_mode == INTEGRATION_LOCAL
    report = WindowReport(window_id=uuid.uuid4().hex[:8], options=options, started_at=clock())
    deadline = report.started_at + options.duration_seconds
    control = QueueStopControl(store)
    window_wall_start = time.time()  # ledger timestamps are wall-clock even when the window runs on an injected clock
    report.preflight, report.recovered = preflight(
        store, project, config, options, base_ref=base_ref, runtime=runtime, provider_check=provider_check, repo_state=hooks.repo_state,
        checkout_ref=checkout_ref, live_baseline=live_baseline, startup_recoveries=startup_recoveries,
    )
    attached_scope = getattr(store, "selection_scope", None)
    if attached_scope is not None:
        mismatch = ((options.scope_id is not None and options.scope_id != attached_scope.id)
            or (options.required_label is not None
                and options.required_label.casefold() != (attached_scope.label or "").casefold()))
        if mismatch:
            report.preflight.append(Check("selection_scope", False, "requested scope differs from the Store's attached scope; nothing started"))
        else:
            options.scope_id, options.required_label = attached_scope.id, attached_scope.label
    if (options.required_label or options.scope_id) and not getattr(store, "selection_scope", None):
        from .selection_scope import ScopeError, attach, refresh, resolve_scope
        try:
            scope = resolve_scope(store, label=options.required_label, resume=options.scope_id)
            attach(store, project, config, scope, integration_ref=base_ref)
            refresh(store)
            options.required_label, options.scope_id = scope.label, scope.id
        except ScopeError as exc:
            report.preflight.append(Check("selection_scope", False, str(exc)))
    if options.required_label and options.tasks:
        conflicts = [task_id for task_id in options.tasks if store.get_task(task_id) is None
            or outside_label_selector(store, store.get_task(task_id), options.required_label)]
        report.preflight.append(Check("label_selector", not conflicts,
            "explicit tasks match scope" if not conflicts else "explicit task conflicts with label scope: " + ", ".join(conflicts)))
    if options.auto_merge_ff and merge_pr is None:
        report.preflight.append(Check("merge_adapter", False, merge_setup_error or "no fast-forward merge adapter configured"))
    pending_records: list[TaskRecord] = []
    active_landing_recovery = None
    if options.auto_merge_ff and list_prs is not None:
        pending = []
        try:
            if callable(getattr(merge_pr, "preflight", None)):
                policy_error = merge_pr.preflight()
                report.preflight.append(Check("hosted_landing_policy", policy_error is None, policy_error or f"{options.merge_policy} guarded exact-candidate landing policy"))
            pending = list_prs(project)
            active_probe = getattr(merge_pr, "active_recovery", None)
            active_landing_recovery = active_probe() if callable(active_probe) else None
            if active_landing_recovery:
                problem = merge_pr.recovery_preflight(pending)
                if problem:
                    raise RuntimeError(problem)
                if options.tasks is not None and any(
                    record["task_id"] not in options.tasks
                    for record in active_landing_recovery["records"]
                ):
                    raise RuntimeError("active landing recovery is outside selected tasks")
                if any(outside_label_selector(store, store.get_task(record["task_id"]), options.required_label)
                       for record in active_landing_recovery["records"]):
                    raise RuntimeError("active landing recovery is outside selected label scope")
                pending = []  # only the precisely journaled recovery owns these PRs
            if callable(getattr(merge_pr, "pending_records", None)):
                for record in ([] if active_landing_recovery else merge_pr.pending_records()):
                    if not any(pr.get("url") == record.pr_url for pr in pending):
                        latest = store.latest_candidate(record.task_id)
                        if not latest or latest["sha"] != record.integrated_candidate:
                            raise RuntimeError("interrupted landing differs from the latest candidate; reconcile before continuing")
                        pending.append({"url": record.pr_url, "headRefName": f"wave/task-{record.task_id}"})
        except Exception as exc:  # noqa: BLE001 -- preflight failure must still finalize its report
            report.preflight.append(Check("prior_pr_lookup", False, f"{type(exc).__name__}: {exc}"))
        owned = True
        for pr in pending:
            head_ref = str(pr.get("headRefName", ""))
            raw_id = head_ref.removeprefix("wave/task-")
            possible_ids = {raw_id, raw_id.rsplit("-", 1)[0]} if head_ref.startswith("wave/task-") else set()
            owners = []
            for possible_id in possible_ids:
                task = store.get_task(possible_id)
                candidate = store.latest_candidate(possible_id) if task else None
                if candidate and is_task_pr_branch(head_ref, possible_id, str(candidate["sha"])):
                    owners.append((possible_id, task, candidate))
            if len(owners) != 1:
                owned = False
                break
            task_id, task, candidate = owners[0]
            sha = str(candidate["sha"])
            owned = bool(task["status"] == TaskStatus.DONE and task["stage"] == Stage.DONE
                         and (options.tasks is None or task_id in options.tasks)
                         and not outside_label_selector(store, task, options.required_label)
                         and pr.get("url") and all(store.has_evidence(task_id, sha, kind) for kind in
                             (EvidenceKind.VALIDATION, EvidenceKind.REVIEW, EvidenceKind.INTEGRATION)))
            if not owned:
                break
            pending_records.append(TaskRecord(task_id, title=str(task["title"]), outcome="done",
                pr_url=pr["url"], ready_for_merge=True, integrated_candidate=sha))
        if owned:
            try:
                pending_records = _landing_order(store, pending_records, hooks)
                validate = getattr(merge_pr, "validate_records", None)
                if callable(validate) and pending_records:
                    problem = validate(pending_records, deadline)
                    if problem:
                        raise RuntimeError(problem)
            except Exception as exc:  # noqa: BLE001 - preflight reports an unavailable ordering check instead of crashing
                owned = False
                report.preflight.append(Check("prior_pr_order", False, f"cannot verify pending candidate order: {exc}"))
        report.preflight.append(Check("prior_prs", owned,
            "no prior wave PR, or an owned evidenced candidate chain to resume" if owned else
            "prior PR is ambiguous, unowned, blocked or outside the selected tasks; resolve it before proceeding"))
    if prepare_staging is not None and not active_landing_recovery and not local and all(check.name == "providers" or check.ok or not check.fatal for check in report.preflight):
        try:
            prepare_staging()
            report.preflight.append(Check("staging", True, f"{staging_ref or STAGING_REF} is ready for this window"))
        except RuntimeError as exc:
            report.preflight.append(Check("staging", False, str(exc), fix="merge or delete the old wave/staging branch, then rerun"))
    # Only a verified temporary capacity wait may yield to retained work. A
    # targeted child rechecks immutable admission at the ordinary dispatch lock.
    retained_runner = hooks.run_retained_stage
    retained_only = (
        retained_runner is not None
        and not active_landing_recovery
        and allow_retained_stages(store, project, options, report.preflight)
    )
    if retained_only and retained_runner is not None:
        hooks = replace(hooks, run_task=retained_runner)
    implementation_only = any(check.provider_readiness == "implementation_only" for check in report.preflight)
    if not retained_only and not implementation_only:
        _refresh_window_provider_checks(
            store, project, config, options, base_ref, report.preflight, provider_check,
            pending_delivery=bool(active_landing_recovery or pending_records), deadline=deadline,
            should_stop=control.blocks_admission, clock=clock,
        )
        implementation_only = any(check.provider_readiness == "implementation_only" for check in report.preflight)
    failed = [check for check in report.preflight if not check.ok and check.fatal]
    if failed:
        report.refused = True
        report.stop_reason = "preflight refused: " + "; ".join(f"{check.name}: {check.detail}" for check in failed)
        record_refused(store, report.window_id, {"stop_reason": report.stop_reason, "checks": [c.to_dict() for c in failed]})
        return _finish(store, project, config, report, list_prs, clock, journal=False)

    implementation_pool = _window_provider_pool(config, strict_live=options.strict_live) if implementation_only else None
    record_started(
        store,
        report.window_id,
        {"mode": options.integration_mode, "duration_seconds": options.duration_seconds, "concurrency": options.concurrency, "max_steps": options.max_steps_per_task,
         "scope_id": options.scope_id, "required_label": options.required_label},
    )
    attempted: set[str] = set()
    fingerprint = runtime_fingerprint(project)
    resume: dict[str, int] = {}  # step-capped tasks waiting for another run, and how many they have had
    if options.auto_merge_ff:
        report.initial_repo_state = hooks.repo_state()
    recovered_suffix = False

    def accept_recovery(result):
        nonlocal recovered_suffix
        report.waves.extend(result.get("waves", []))
        report.merged_prs.extend(result.get("merged_prs", []))
        report.landing_results.extend(result.get("landing_results", []))
        for wave in result.get("waves", []):
            for task in wave.tasks:
                if task.task_id not in report.selected:
                    report.selected.append(task.task_id)
                attempted.add(task.task_id)
        report.final_repo_state = hooks.repo_state()
        recovered_suffix = True
        if not result.get("ok"):
            report.stop_reason = "auto-merge recovery stopped: " + str(result.get("reason", "recovery unverified"))
            return False
        return True

    def land(record, suffix):
        if clock() >= deadline:
            report.time_limit_reached = True
            return False
        if control.blocks_admission():
            report.stop_reason = "queue admission " + control.state_label()
            return False
        if not record.ready_for_merge or not record.pr_url:
            report.stop_reason = "auto-merge stopped: completed task has no published PR"
            return False
        blocked = externally_blocked(store, record.task_id)
        if blocked is not None:  # a recorded permission denial is never asked again until an operator clears it
            report.stop_reason = (f"auto-merge stopped: task {record.task_id} needs {blocked.get('needed')} ({str(blocked.get('reason'))[:120]}); "
                                  f"after access is granted run `stagemesh delivery-unblock --task {record.task_id}`")
            return False
        try:
            problem = objective_delivery_problem(store, record.task_id, record.integrated_candidate, project)
            if problem:
                raise ValueError(problem)
            validate = getattr(merge_pr, "validate_records", None)
            if callable(validate):
                problem = validate([record], deadline)
                if problem:
                    raise RuntimeError(problem)
            # Merge-policy handoff: re-read the protected approval inputs once more and bind the accepted receipt to the exact SHA.
            approval = check_accountable_approval(
                store, project, record.task_id, BOUNDARY_PROMOTION, candidate_sha=record.integrated_candidate
            )
            if approval is not None and not approval.allowed:
                merged = {
                    "merged": False,
                    "reason": approval.reason,
                    "approval": refusal_detail(approval, BOUNDARY_PROMOTION, record.integrated_candidate),
                }
            else:
                if approval is not None:
                    record_promotion_evidence(store, record.task_id, record.integrated_candidate, approval)
                problem = objective_delivery_problem(store, record.task_id, record.integrated_candidate, project)
                if problem:
                    raise ValueError(problem)
                merged = merge_pr(record, deadline)
        except Exception as exc:  # noqa: BLE001 -- fail closed on any injected landing failure
            merged = {"merged": False, "reason": f"{type(exc).__name__}: {exc}"}
        report.landing_results.append(merged)
        if "remote_landed" in merged:
            report.final_repo_state = hooks.repo_state()
        if not merged.get("merged"):
            recover = getattr(merge_pr, "recover", None)
            if not retained_only and merged.get("refresh_required") and merged.get("remote_landed") is False and callable(recover):
                if len(attempted | {task.task_id for task in suffix}) > options.max_tasks:
                    report.task_limit_reached = True
                    report.stop_reason = "landing recovery suffix exceeds this window's task budget; published work retained"
                    return False
                try:
                    # Recovery may discover deferred publications beyond this
                    # published suffix; reserve room for earlier attempted work.
                    recovery_options = replace(options, max_tasks=options.max_tasks - len(
                        attempted - {task.task_id for task in suffix}))
                    return accept_recovery(recover(suffix, merged, deadline, hooks, recovery_options))
                except Exception as exc:  # noqa: BLE001 - recovery failure must stop the bounded window cleanly
                    report.stop_reason = f"auto-merge recovery stopped: {type(exc).__name__}: {exc}"
                    return False
            if merged.get("remote_landed") is True:
                record.landing = "remote_landed_sync_blocked"
            why = str(merged.get("reason", "landing unverified"))
            outcome = record_landing_result(store, record.task_id, record.integrated_candidate, why)
            if outcome["permission_denied"]:  # one blocker, no second route to the same action
                record_external_block(store, record.task_id, record.integrated_candidate, why, "permission to merge this pull request")
                record.landing = "externally_blocked"
                why = (f"permission to merge was denied ({why[:160]}); the PR and its verified head are preserved. Grant access, then "
                       f"`stagemesh delivery-unblock --task {record.task_id}`")
            report.stop_reason = "auto-merge stopped: " + why
            return False
        if "task_id" not in merged:
            merged["task_id"] = record.task_id
        report.merged_prs.append(merged)
        record.pr_state, record.ready_for_merge, record.landing = "MERGED", False, "fast_forward_merged"
        if on_merged is not None:
            try:
                on_merged(record.task_id)  # e.g. close the upstream issue now that the exact head is merged; advisory only
            except Exception as exc:  # noqa: BLE001 - outbound sync never alters landing results, but a failure is visible
                record_audit(store, "source.outbound_after_merge_failed", {"task_id": record.task_id, "error": f"{type(exc).__name__}: {exc}"[:300]})
        report.final_repo_state = hooks.repo_state()
        return True

    def arm_follow_ups() -> None:
        """Hand deliveries this window could not finish to the single follow-up mechanism. Never alters the window's own outcome."""
        if not options.follow_up or local:
            return
        try:
            task_ids = [*report.selected, *(record.task_id for record in pending_records), *(task.task_id for task in report.tasks)]
            report.follow_ups = register_pending_follow_ups(
                store, project, task_ids,
                repository=repository if repository is not None else repository_of(project),
                open_prs=options.open_prs, merge_authorized=options.auto_merge_ff,
                merge_policy=options.merge_policy, required_checks=options.required_checks,
                authorized_by="run-window --follow-up" + (f" --merge-policy {options.merge_policy}" if options.auto_merge_ff else ""),
                window_id=report.window_id, base_argv=_resume_argv(options), base=base_ref.removeprefix("refs/heads/"),
                scheduler=follow_up_scheduler, interval_seconds=options.follow_up_interval_seconds,
                ttl_seconds=options.follow_up_ttl_seconds, window_seconds=min(options.duration_seconds, 1800.0), clock=clock,
                landing_since=window_wall_start,
            )
        except Exception as exc:  # noqa: BLE001 - a follow-up problem is reported, never allowed to hide the window's result
            report.follow_ups = [{"state": "error", "reason": f"{type(exc).__name__}: {exc}"}]

    def refresh_admission_sources() -> bool:
        from .selection_scope import ScopeError, refresh
        from .task_sources import SourceRefreshBusy, refresh_unscoped_sources, task_sources_from_config

        try:
            if getattr(store, "selection_scope", None):
                refresh(store)
            else:
                refresh_unscoped_sources(
                    store, project, task_sources_from_config(config),
                    preserve_existing_dependencies=True, integration_ref=base_ref,
                )
        except ScopeError as exc:
            report.stop_reason = str(exc)
        except SourceRefreshBusy as exc:
            report.stop_reason = f"{exc.code}: {exc}"
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            report.stop_reason = f"source_refresh_incomplete: source refresh incomplete ({type(exc).__name__}); no new work admitted"
        return report.stop_reason is None

    try:
        if active_landing_recovery:
            accept_recovery(merge_pr.resume_recovery(deadline, hooks, options))
        for index, pending_record in enumerate(pending_records):
            if report.stop_reason:
                break
            if len(attempted) >= options.max_tasks:
                report.task_limit_reached = True
                break
            if not land(pending_record, pending_records[index:]):
                break
            if recovered_suffix:
                break
            report.merged_prs[-1]["resumed"] = True
            attempted.add(pending_record.task_id)
        while report.stop_reason is None:
            if control.blocks_admission():
                report.stop_reason = "queue admission " + control.state_label()
                break
            if clock() >= deadline:
                report.time_limit_reached = True
                break
            window_budget = check_window_budget(store, window_wall_start, BudgetPolicy.from_config(config.budgets))
            if window_budget is not None:  # a wave boundary: nothing is running, nothing is interrupted
                report.stop_reason = f"provider-call budget reached for this window ({window_budget.detail}; limit {window_budget.limit}); work is preserved"
                break
            room = options.max_tasks - len(attempted) + len(resume)
            source_version = store.conn.execute("PRAGMA data_version").fetchone()[0]
            if room > 0 and not refresh_admission_sources():
                break
            # Fill the bounded wave with compatible work, not merely the first
            # N queue entries that the wave would then have to serialize.
            def planned_baseline(task_id: str) -> str | None:
                return (
                    hooks.target_sha()
                    if options.advance_baselines and should_advance_baseline(store, task_id, hooks)
                    else store.task_baseline(task_id)
                )

            if retained_only:
                def planning_block(task_id: str) -> str | None:
                    return _retained_stage_block(store, task_id)
            elif implementation_pool is not None:
                def planning_block(task_id: str) -> str | None:
                    return _approved_implementation_block(store, project, implementation_pool, task_id, planned_baseline(task_id))
            else:
                planning_block = _governed_window_planning_block(store, project, config, options, planned_baseline)
            continuing, deferred = select_tasks(
                store, attempted=set(), limit=room, only=list(resume), fingerprint=fingerprint,
                project=project, compatible_with=[], required_label=options.required_label,
                materialize_contracts=not retained_only, planning_block=planning_block,
            )
            report.not_selected.update(deferred)

            if len(attempted) >= options.max_tasks and not continuing:
                report.task_limit_reached = True
                break
            fresh, skipped = (
                select_tasks(
                    store,
                    attempted=attempted | set(resume),
                    limit=min(room - len(continuing), options.max_tasks - len(attempted)),
                    only=options.tasks,
                    fingerprint=fingerprint,
                    project=project,
                    compatible_with=continuing,
                    required_label=options.required_label,
                    materialize_contracts=not retained_only,
                    planning_block=planning_block,
                )
                if len(attempted) < options.max_tasks and room - len(continuing) > 0
                else ([], {})
            )
            report.not_selected.update(skipped)
            batch = [*continuing, *fresh]
            if not batch:
                break
            for task_id in batch:
                from .selection_scope import record_task
                record_task(store, task_id)
                record_task_context(
                    store,
                    report.window_id,
                    task_id,
                    {
                        "integration_mode": options.integration_mode,
                        "integration_ref": base_ref if local else staging_ref,
                        "open_prs": options.open_prs,
                        "resume_command": _resume_command(options),
                    },
                )
            for task_id in batch:
                report.not_selected.pop(task_id, None)
            for task_id in fresh:  # a recoverable block is reconsidered here, before the wave runs the task
                entry = reenter_blocked_task(store, task_id, fingerprint)
                if entry is not None:
                    report.reentered.append(entry)
                report.not_selected.pop(task_id, None)
            before = {task_id: progress_state(store, task_id) for task_id in batch}
            def admit_ready(*, fresh=fresh, batch=batch, before=before, planning_block=planning_block) -> list[str]:
                nonlocal source_version
                remaining = options.max_tasks - len(attempted) - len(fresh)
                if remaining <= 0:
                    return []
                # Workers write through other connections. Reuse the refresh on
                # an immediate repeat of this callback with no intervening commit.
                version = store.conn.execute("PRAGMA data_version").fetchone()[0]
                if getattr(store, "selection_scope", None) or version != source_version:
                    if not refresh_admission_sources():
                        return []
                    source_version = version
                added, reasons = select_tasks(
                    store, attempted=attempted | set(resume) | set(fresh), limit=remaining,
                    only=options.tasks, fingerprint=fingerprint, project=project, required_label=options.required_label,
                    materialize_contracts=not retained_only,
                    planning_block=planning_block,
                )
                report.not_selected.update(reasons)
                if options.auto_merge_ff:
                    # DONE on staging is not remote prerequisite delivery. Keep
                    # those dependents for the next, safely landed frontier.
                    safe = []
                    for task_id in added:
                        waiting = [str(row["depends_on_task_id"]) for row in store.conn.execute(
                            "SELECT depends_on_task_id FROM task_dependencies WHERE task_id=?", (task_id,)
                        ) if str(row["depends_on_task_id"]) in batch]
                        if waiting:
                            report.not_selected[task_id] = "waiting for prerequisite landing: " + ", ".join(waiting)
                        else:
                            safe.append(task_id)
                    added = safe
                for task_id in added:
                    record_task(store, task_id)
                    entry = reenter_blocked_task(store, task_id, fingerprint)
                    if entry is not None:
                        report.reentered.append(entry)
                    report.not_selected.pop(task_id, None)
                    before[task_id] = progress_state(store, task_id)
                    record_task_context(
                        store, report.window_id, task_id,
                        {"integration_mode": options.integration_mode,
                         "integration_ref": base_ref if local else staging_ref,
                         "open_prs": options.open_prs, "resume_command": _resume_command(options)},
                    )
                fresh.extend(added)
                batch.extend(added)
                return added

            def admission_problem() -> str | None:
                if report.stop_reason:
                    return report.stop_reason
                verdict = check_window_budget(store, window_wall_start, BudgetPolicy.from_config(config.budgets))
                if verdict is None:
                    return None
                return (f"provider-call budget reached for this window ({verdict.detail}; limit {verdict.limit}); "
                        "work is preserved")


            wave = run_wave(
                store,
                batch,
                hooks,
                concurrency=options.concurrency,
                max_steps=options.max_steps_per_task,
                advance_baselines=options.advance_baselines and not retained_only,
                unblock_blocked=False,
                open_prs=options.open_prs,
                integration_mode=options.integration_mode,
                staging_ref=None if local else staging_ref,
                deadline=deadline,
                clock=clock,
                ordered_publication=options.auto_merge_ff or options.batch_ci,
                project=project,
                verification_concurrency=options.verification_concurrency,
                admit_tasks=admit_ready,
                admission_problem=admission_problem,
                ci_mode=options.ci_mode,
                batch_ci=options.batch_ci,
                draft_only=options.draft_prs,
            )
            attempted.update(fresh)
            report.selected.extend(task_id for task_id in batch if task_id not in report.selected)
            report.waves.append(wave)
            for record in wave.tasks:
                resume.pop(record.task_id, None)
                if record.outcome == "open" and record.stop_reason == "MAX_STEPS":
                    count = sum(1 for entry in report.continued if entry["task_id"] == record.task_id)
                    progressed = _meaningful_progress(store, record.task_id, before.get(record.task_id))
                    wave_run = sum(
                        1
                        for previous_wave in report.waves
                        if any(task.task_id == record.task_id for task in previous_wave.tasks)
                    )
                    note = continuation(
                        store,
                        record.task_id,
                        count,
                        options.max_continuations,
                        progressed,
                        window_id=report.window_id,
                        wave_run=wave_run,
                        child_steps=record.child_steps,
                        step_limit=options.max_steps_per_task,
                    )
                    if note["continue"]:
                        record.step_budget_state = "outer_continuation_scheduled"
                        resume[record.task_id] = count + 1
                        report.continued.append(note)
                    else:
                        record.step_budget_state = (
                            "continuation_limit_exhausted"
                            if count >= options.max_continuations
                            else "no_progress"
                            if not progressed
                            else "continuation_refused"
                        )
                        record.reason = f"{record.reason}; not continued: {note['why']}"
            if wave.stopped_early or not wave.ok:
                report.stop_reason = wave.stop_reason or "the wave reported a violation"
                break
            if options.auto_merge_ff:
                try:
                    ready = _landing_order(store, [record for record in wave.tasks if record.outcome == "done"], hooks)
                    validate = getattr(merge_pr, "validate_records", None)
                    if callable(validate) and ready:
                        problem = validate(ready, deadline)
                        if problem:
                            raise RuntimeError(problem)
                except Exception as exc:  # noqa: BLE001 - landing must fail closed with the exact reason
                    report.stop_reason = f"auto-merge stopped: cannot verify candidate order: {exc}"
                    break
                if options.batch_ci and len(ready) > 1:
                    combined = ready[-1]
                    t0 = clock()
                    recovered_suffix = False
                    landed_ok = land(combined, ready)
                    ci_wait = max(0.0, clock() - t0)
                    report.ci_wait_seconds += ci_wait
                    if landed_ok:
                        for intermediate in ready[:-1]:
                            intermediate.pr_state = "MERGED"
                            intermediate.ready_for_merge = False
                            intermediate.landing = "fast_forward_merged"
                            store.add_audit_event("window.fast_forward_merged", {
                                "task_id": intermediate.task_id,
                                "candidate_sha": intermediate.integrated_candidate,
                                "combined_sha": combined.integrated_candidate,
                                "batched": True,
                                "pr": report.merged_prs[-1].get("pr") if report.merged_prs else None,
                            })
                            report.merged_prs.append({
                                "merged": True,
                                "task_id": intermediate.task_id,
                                "batched": True,
                                "candidate_sha": intermediate.integrated_candidate,
                                "combined_sha": combined.integrated_candidate,
                                "pr": report.merged_prs[-1].get("pr") if report.merged_prs else None,
                            })
                        duplicate_avoided = len(ready) - 1
                        report.duplicate_runs_avoided += duplicate_avoided
                        batch_entry = {
                            "batch_id": f"batch-{int(wave.started_at)}",
                            "task_ids": [r.task_id for r in ready],
                            "combined_sha": combined.integrated_candidate,
                            "duplicate_runs_avoided": duplicate_avoided,
                            "ci_wait_seconds": ci_wait,
                            "status": "merged",
                        }
                        report.batch_results.append(batch_entry)
                        store.add_audit_event("batch.integrated", batch_entry)
                    else:
                        blocker = externally_blocked(store, combined.task_id)
                        if blocker is not None:
                            for intermediate in ready[:-1]:
                                record_external_block(store, intermediate.task_id, intermediate.integrated_candidate,
                                                      str(blocker.get("reason") or "batch landing permission denied"),
                                                      str(blocker.get("needed") or "permission to merge this pull request"))
                                intermediate.landing, intermediate.ready_for_merge = "externally_blocked", False
                else:
                    for index, record in enumerate(ready):
                        recovered_suffix = False
                        t0 = clock()
                        landed = land(record, ready[index:])
                        report.ci_wait_seconds += max(0.0, clock() - t0)
                        if not landed:
                            break
                        if recovered_suffix:
                            break
                if report.stop_reason:
                    break
            if wave.time_limit_reached:
                report.time_limit_reached = True
                break
    except KeyboardInterrupt:
        report.interrupted = True
        report.stop_reason = "interrupted: KeyboardInterrupt"
        return _finish(store, project, config, report, None, clock, journal=True)
    except BaseException as exc:
        report.interrupted = True
        report.stop_reason = f"interrupted: {type(exc).__name__}"
        arm_follow_ups()
        _finish(store, project, config, report, list_prs, clock, journal=True)
        raise
    arm_follow_ups()
    return _finish(store, project, config, report, list_prs, clock, journal=True)


def _window_capability_summary(
    store: Store, project: Path, task_id: str
) -> dict[str, Any]:
    requested: tuple[str, ...] = ()
    frozen = store.task_contract(task_id)
    if frozen is not None:
        try:
            requested = bound_contract_from_record(dict(frozen)).contract.capability_refs
        except (ContractError, TypeError, ValueError) as exc:
            return {
                "task_id": task_id,
                "status": "unavailable",
                "reason": f"invalid frozen contract: {exc}"[:300],
                "requested": [],
                "capabilities": [],
            }
    try:
        return {
            "status": "available",
            **task_capability_summary(
                project, store.conn, task_id, requested=requested
            ),
        }
    except (CapabilityRegistryError, OSError) as exc:
        return {
            "task_id": task_id,
            "status": "unavailable",
            "reason": str(exc)[:300],
            "requested": list(requested),
            "capabilities": [],
        }


def _finish(
    store: Store,
    project: Path,
    config: StageMeshConfig,
    report: WindowReport,
    list_prs: PrLister | None,
    clock: Callable[[], float],
    *,
    journal: bool,
) -> WindowReport:
    QueueStopControl(store).complete_if_idle()
    report.finished_at = clock()
    if not report.batch_results:
        for wave in report.waves:
            report.duplicate_runs_avoided += wave.duplicate_runs_avoided
            report.ci_wait_seconds += wave.ci_wait_seconds
            report.batch_results.extend(wave.batch_results)
    if report.stop_reason is None:
        admission_refusal = report.admission_refusal_reason
        if admission_refusal and not any(
            _task_source_still_actionable(store, task.task_id)
            for task in report.tasks
            if str(task.stop_reason or "").startswith("REFUSED:")
        ):
            admission_refusal = None
        report.stop_reason = report.no_progress_reason or admission_refusal
    path = report.options.report_path
    if journal:
        record_finished(
            store,
            report.window_id,
            {
                "ok": report.ok,
                "stop_reason": report.stop_reason,
                "time_limit_reached": report.time_limit_reached,
                "counts": report.counts(),
                "prs": [task.pr_url for task in report.tasks if getattr(task, "pr_url", None)],
                "report": None if path is None else str(path),
            },
        )
    try:
        report.readiness = build_readiness(store, project, config, list_prs=list_prs, strict_live=report.options.strict_live)
    except Exception as exc:  # noqa: BLE001 - the report must still be written
        report.readiness = {"error": f"{type(exc).__name__}: {exc}"}
    prs = (report.readiness or {}).get("wave_prs", {}).get("prs", [])
    mine = {task.pr_url for task in report.tasks if getattr(task, "pr_url", None)}
    report.open_wave_prs = [
        {**pr, "opened_this_window": pr.get("url") in mine} for pr in prs  # already in stack (merge) order
    ]
    report.capability_usage = {
        task.task_id: _window_capability_summary(store, project, task.task_id)
        for task in report.tasks
    }
    report.next_command = next_command(report, store)
    from .selection_scope import preview
    report.scope = preview(store, project, replace(config.task_selection, required_label=report.options.required_label))
    if path is not None:
        try:
            path.write_text(json.dumps(report.to_dict(), indent=2, sort_keys=True, default=str), encoding="utf-8")
        except OSError as exc:
            report.report_error = f"cannot write the report to {path}: {exc}"
            report.stop_reason = report.stop_reason or report.report_error
            if journal:  # append the corrected final state; last_window uses the newest finish event
                record_finished(
                    store,
                    report.window_id,
                    {
                        "ok": False,
                        "stop_reason": report.stop_reason,
                        "time_limit_reached": report.time_limit_reached,
                        "counts": report.counts(),
                        "prs": [task.pr_url for task in report.tasks if getattr(task, "pr_url", None)],
                        "report": str(path),
                    },
                )
    return report


# --- the report -----------------------------------------------------------------------------------------------------------------


def _format_scope_summary(scope: dict[str, Any]) -> str:
    """Human summary; the persisted JSON report retains complete exclusions."""
    label = scope.get("label")
    selector = f"label {label!r}" if label else "unfiltered"
    summary = (
        f"{selector}; {scope.get('eligible', 0)} eligible of "
        f"{scope.get('matching', 0)} matching; {scope.get('blocked', 0)} blocked; "
        f"{scope.get('excluded', 0)} excluded"
    )
    dependencies = scope.get("out_of_scope_dependencies") or []
    if dependencies:
        summary += f"; {len(dependencies)} out-of-scope dependency blocker(s)"
    if scope.get("source_fresh") is False:
        summary += "; source scan is stale"
    return summary


_COMPACT_EXCLUSION_ID_LIMIT = 8


def _format_task_ids(task_ids: list[str], *, limit: int = _COMPACT_EXCLUSION_ID_LIMIT) -> str:
    shown = task_ids[:limit]
    rendered = ", ".join(shown)
    remaining = len(task_ids) - len(shown)
    return rendered + (f", ... (+{remaining} more)" if remaining else "")


def format_left_alone(not_selected: dict[str, str], *, verbose: bool = True) -> str:
    """Show all grouped exclusions or a short summary of actionable exclusions."""
    ordered = sorted(not_selected.items(), key=lambda kv: _task_sort_key(kv[0]))
    if verbose:
        return "left alone: " + "; ".join(
            f"{', '.join(entry['tasks'])} ({entry['reason']})"
            for entry in consolidate_blockers(ordered, exact=True)
        )
    actionable = [
        (task_id, reason) for task_id, reason in ordered
        if "; next: " in reason or reason.startswith((
            _HUMAN_DECISION_PREFIX, "BLOCKED_EXTERNAL_DEPENDENCY:", "source contract declares BLOCKED",
            "blocked with no recorded cause",
        ))
    ]
    groups = consolidate_blockers(actionable, exact=True)
    groups.sort(key=lambda group: (
        not group["reason"].startswith(_HUMAN_DECISION_PREFIX), "; next: " not in group["reason"],
    ))
    displayed = groups[:2]
    lines = [f"left alone: {len(not_selected)} task(s)"]
    lines.extend(f"  {_format_task_ids(group['tasks'])}: {group['reason']}" for group in displayed)
    if len(not_selected) > sum(min(group["count"], _COMPACT_EXCLUSION_ID_LIMIT) for group in displayed):
        lines.append("  full exclusions: use --verbose or --json")
    return "\n".join(lines)


def format_window_checks(
    checks: list[Check], *, verbose: bool, next_command: str = "",
) -> list[str]:
    lines = []
    for check in checks:
        stale_override = check.ok and check.name == "runtime" and bool(check.fix)
        if not verbose and check.ok and not stale_override:
            continue
        status = "warn" if stale_override else "ok" if check.ok else "FAIL" if check.fatal else "warn"
        lines.append(f"[{status}] {check.name}: {check.detail}")
        if not verbose and check.fix and check.fix != next_command:
            lines.append(f"  fix: {check.fix}")
    return lines


def _format_compact_next_command(command: str) -> str:
    for action in (_HUMAN_DECISION_ACTION, _EXTERNAL_EVIDENCE_ACTION, _UNEXPLAINED_BLOCK_ACTION, _SOURCE_BLOCK_ACTION):
        prefix, suffix = action.split("{}")
        if command.startswith(prefix) and command.endswith(suffix):
            task_ids = command.removeprefix(prefix).removesuffix(suffix).split(", ")
            return action.format(_format_task_ids(task_ids))
    return command


def format_window_report(report: WindowReport, *, verbose: bool = True) -> str:
    verdict = "REFUSED TO START" if report.refused else "OK" if report.ok else "STOPPED"
    minutes = max(0.0, report.finished_at - report.started_at) / 60
    lines = [f"run window {report.window_id}: {verdict} ({minutes:.1f} min of {report.options.duration_seconds / 60:.0f}, mode {report.options.integration_mode}, ci-mode {report.options.ci_mode})"]
    if report.scope:
        lines.append("scope: " + _format_scope_summary(report.scope))
    if report.stop_reason:
        lines.append(f"  stopped by: {report.stop_reason}")
    elif report.time_limit_reached:
        lines.append("  ended: time budget reached (clean stop)")
    elif report.task_limit_reached:
        lines.append(f"  ended: task limit ({report.options.max_tasks}) reached")
    elif any(task.outcome in ("blocked", "blocked_needs_decision") for task in report.tasks):
        lines.append("  ended: attempted work is blocked; see the task reason and next action")
    elif any(reason.startswith("BLOCKED_EXTERNAL_DEPENDENCY:") for reason in report.not_selected.values()):
        lines.append("  ended: selected work is blocked on external evidence; see the task reason and next action")
    elif any(reason.startswith(_HUMAN_DECISION_PREFIX) for reason in report.not_selected.values()):
        lines.append("  ended: selected work needs an operator decision")
    else:
        lines.append("  ended: no eligible work left")
    checks = format_window_checks(report.preflight, verbose=verbose, next_command=report.next_command)
    if checks or verbose:
        lines.append("preflight:")
        lines.extend(f"  {check}" for check in checks)
    if report.recovered:
        recovered = (
            ", ".join(f"{r['execution_id']} (task {r['task_id']}: {r['action']})" for r in report.recovered)
            if verbose else str(len(report.recovered))
        )
        lines.append("recovered dead executions: " + recovered)
    if verbose and report.waves:
        coding_peak = max(wave.capacity.get("peak_coding", 0) for wave in report.waves)
        verification_peak = max(wave.capacity.get("peak_verification", 0) for wave in report.waves)
        lines.append(f"capacity: coding target {report.options.concurrency}, peak {coding_peak}; "
                     f"verification limit {report.options.verification_concurrency}, peak {verification_peak}")
    counts = report.counts()
    lines.append(f"what ran: {len(report.tasks)} task(s)" + (" - " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) if counts else ""))
    for task in report.tasks:
        landing = {"pr_opened": " -> PR opened", "locally_integrated": " -> integrated locally", "staged_not_published": " -> staged, no PR", "pr_failed": " -> PR NOT opened", "fast_forward_merged": " -> fast-forward merged"}.get(task.landing or "", "")
        stopped = f" ({task.stop_reason})" if not verbose and task.stop_reason and task.outcome != "done" else ""
        lines.append(f"  {task.task_id}: {task.outcome}{stopped}{landing} - {task.title}")
        if verbose:
            lines.append(
                f"      bounded work: {task.runs} wave run(s), {task.child_steps} child step(s)"
                + (f", step limit {task.step_limit}" if task.step_limit is not None else "")
                + (f", state {task.step_budget_state}" if task.step_budget_state else "")
            )
        capability_report = (report.capability_usage.get(task.task_id) or {}) if verbose else {}
        if capability_report.get("status") == "available":
            capability_rows = capability_report.get("capabilities") or []
            requested = capability_report.get("requested") or []
            observed = [
                row
                for row in capability_rows
                if (row.get("usage") or {}).get("status") != "not-observed"
            ]
            lines.append(
                f"      capabilities: {len(requested)} requested; {len(observed)} observed; "
                f"policy={capability_report.get('skill_evidence_mode', 'unknown')}; "
                f"binding={(capability_report.get('policy_binding') or {}).get('state', 'unknown')}"
            )
        elif capability_report:
            lines.append("      capabilities: unavailable")
        if task.reason and task.outcome not in ("done",):
            lines.append(f"      why: {task.reason}")
        if task.tool_failure:
            lines.append(
                f"      tool failure: {task.tool_failure['kind']} ({task.tool_failure['status']}); "
                f"next: {task.tool_failure['next_action']}"
            )
        if task.pr_url:
            lines.append(f"      {task.pr_url}")
        if task.pr_error:
            lines.append(f"      PR error: {task.pr_error}")
    for entry in report.reentered if verbose else ():
        attempt = entry.get("attempt")
        total = entry.get("of")
        budget = f" (attempt {attempt} of {total})" if attempt is not None and total is not None else ""
        lines.append(
            f"  reconsidered blocked task {entry['task_id']}{budget}: "
            f"was blocked because {entry.get('was_blocked_because', 'reason not recorded')}"
        )
    for entry in report.continued:
        lines.append(f"  resumed {entry['task_id']} after the step cap (run {entry['attempt'] + 1}): stage {entry['stage']}, candidate {str(entry['candidate_sha'])[:7]}")
    if report.not_selected:
        lines.append(format_left_alone(report.not_selected, verbose=verbose))
    for entry in report.follow_ups:
        if entry.get("state") in ("registered", "existing"):
            where = "scheduled" if entry.get("scheduled") else "NOT scheduled (" + str(entry.get("reason", "")) + ")"
            lines.append(f"  follow-up for {entry['task_id']}: {where}; authorized: {', '.join(entry.get('scope', []))}; ends when delivered, blocked or expired")
        else:
            lines.append(f"  follow-up for {entry.get('task_id', '?')}: {entry.get('state')}: {entry.get('reason', '')}")
    if report.merged_prs:
        lines.append("fast-forward merged: " + ", ".join("#" + str(item["pr"]) for item in report.merged_prs))
    if report.batch_results:
        lines.append(f"batched CI: {report.duplicate_runs_avoided} duplicate run(s) avoided; {report.ci_wait_seconds:.1f}s spent waiting for CI")
        for batch in report.batch_results if verbose else ():
            lines.append(
                f"  batch {batch.get('batch_id', '-')}: {len(batch.get('task_ids', []))} task(s) "
                f"({', '.join(batch.get('task_ids', []))}) combined candidate {str(batch.get('combined_sha', ''))[:7]} -> {batch.get('status', 'complete')}"
            )
    if report.open_wave_prs:
        lines.append("open wave PRs, merge in this order (stacked: each branch carries the ones before it; normal merge commit):")
        lines += [f"  {i}. #{pr['number']} {pr.get('headRefName', '')}{' (this window)' if pr.get('opened_this_window') else ''}: {pr.get('title', '')} {pr.get('url', '')}" for i, pr in enumerate(report.open_wave_prs, 1)]
    elif verbose:
        lines.append("open wave PRs: none")
    if verbose and report.waves:
        first, last = report.waves[0], report.waves[-1]
        lines.append(f"orphan-recovery events: {first.orphan_events_before} -> {last.orphan_events_after}")
        if last.repo_after is not None:
            after = report.final_repo_state or last.repo_after
            lines.append(f"repo: local {after.main_ref} {(after.main_sha or '-')[:7]} vs origin {(after.origin_sha or '-')[:7]}: {after.relation}; main moved: {'YES' if report.to_dict()['main_moved'] else 'no'}")
    ready = report.readiness or {}
    activity = ready.get("activity")
    if activity and (verbose or activity["running_executions"] or activity["active_claims"]):
        lines.append(f"left behind: {activity['running_executions']} running execution(s), {activity['active_claims']} active claim(s)")
    if verbose and ready.get("providers"):
        lines.append("provider health:")
        for item in ready["providers"]:
            lines.append("  " + format_provider_health(item))
    if verbose and ready.get("ledger"):
        led = ready["ledger"]
        lines.append(
            f"ledger: {led['done']} done; {led['retired_closed']} retired; {led['retired_ineligible']} parked; "
            f"{led['open']} open, {led['blocked']} blocked, {led['running']} running"
        )
    if verbose and ready.get("needs_decision"):
        lines.append("needs a design decision: " + "; ".join(f"{d['task_id']} {d['title']}" for d in ready["needs_decision"]))
    if report.report_error:
        lines.append(f"REPORT ERROR: {report.report_error}")
    elif not verbose and report.options.report_path is not None:
        lines.append(f"report: {report.options.report_path}")
    command = report.next_command if verbose else _format_compact_next_command(report.next_command)
    lines.append(f"next: {command}")
    return "\n".join(lines)


def planned_selection(
    store: Store, options: WindowOptions, project: Path | None = None,
    *, config: StageMeshConfig | None = None, base_ref: str | None = None,
    retained_stage_only: bool = False,
    implementation_only: bool = False,
    implementation_pool: ProviderPool | None = None,
) -> tuple[list[str], dict[str, str]]:
    """What a window would pick right now ('run-window --plan'): the same selection, nothing started."""
    fingerprint = None if project is None else runtime_fingerprint(project)
    planning_block = None
    if retained_stage_only:
        def planning_block(task_id: str) -> str | None:
            return _retained_stage_block(store, task_id)
    elif project is not None and config is not None and (implementation_only or config.governance_profile == "governed-sdd"):
        git = GitFacts(project)
        target = (
            staging_target(project, base_ref or "HEAD")[0]
            if options.integration_mode == INTEGRATION_PR else git.resolve(base_ref or "HEAD")
        )

        def planned_baseline(task_id: str) -> str | None:
            if options.advance_baselines and should_advance_baseline_to(store, task_id, target, git.is_ancestor):
                return target
            return store.task_baseline(task_id)

        if implementation_only:
            pool = implementation_pool or _window_provider_pool(config, strict_live=options.strict_live)

            def planning_block(task_id: str) -> str | None:
                return _approved_implementation_block(store, project, pool, task_id, planned_baseline(task_id))
        else:
            planning_block = _governed_window_planning_block(store, project, config, options, planned_baseline)
    return select_tasks(
        store, attempted=set(), limit=options.max_tasks, only=options.tasks, fingerprint=fingerprint,
        project=project, required_label=options.required_label, planning_block=planning_block,
    )


__all__ = [
    "STAGING_REF",
    "Check",
    "WindowOptions",
    "WindowReport",
    "format_window_checks",
    "format_window_report",
    "git_repo_state",
    "next_command",
    "parse_duration",
    "planned_selection",
    "preflight",
    "prepare_staging_ref",
    "provider_pool_check",
    "run_window",
    "select_tasks",
]
