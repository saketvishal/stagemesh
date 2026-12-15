"""Dynamic per-stage provider pools: eligibility checks, automatic fallback and a readable decision log."""

from __future__ import annotations

import inspect
import json
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from .audit import record_audit
from .autonomy.destructive_git import execute_preserved_cleanup
from .autonomy.gitfacts import GitFacts
from .capacity import CapacityKind
from .concurrency import ProviderLimiter
from .config import SELECTION_POLICIES, StageMeshConfig
from .contract_binding import bound_contract_from_record
from .contracts import candidate_workspace, run_gate
from .domain import ExecutionKind, ExecutionStatus
from .efficiency import record_provider_call, take_call_usage
from .execution import MODEL_UNAVAILABLE, PROVIDER_TIMEOUT, ExecutionResult, Executor
from .git import GitError
from .persistence import Store
from .provider_acceptance import (
    LIVE_PASSING,
    PROVIDER_QUALIFICATION_COMMAND_CHANGED,
    live_acceptance_capacity_retry_at,
    live_acceptance_status,
    live_provider_readiness,
    require_dispatch_readiness,
)
from .provider_catalog import catalog_names
from .provider_cooldown import (
    DEFAULT_FAILURE_COOLDOWN_SECONDS,
    DEFAULT_QUOTA_COOLDOWN_SECONDS,
    NO_PROGRESS_THRESHOLD,
    PROVIDER_UNAVAILABLE,
    REPEATED_NO_PROGRESS,
    cleared_at,
    no_progress_streak,
    record_provider_availability,
    retry_deadline,
    unavailable_recovery_cutoff,
)
from .provider_events import CAPABILITY_EVIDENCE_MISSING, CAPABILITY_POLICY_VIOLATION
from .provider_models import canonical_model_id, failure_scope, models_are_distinct
from .provider_pause import is_provider_paused
from .providers import RuntimeCommandAdapter
from .redaction import sanitize_provider_output
from .review import (
    INFRASTRUCTURE_FAILURE,
    VERDICT_REVIEW_INCOMPLETE,
    classify_review_response,
    parse_review_response,
)
from .review_identity import command_digest, command_snapshot, implementation_identity, take_review_identity
from .routing import RoutingMode
from .workspace_guard import EXTERNAL_WORKSPACE_MUTATION, WorkspaceMutation, owned_workspace
from .workspaces import (
    NO_IMPLEMENTATION_CHANGE,
    _task_key,
    prepare_task_workspace,
    remove_task_workspace,
    task_workspace,
)

IMPLEMENT = "IMPLEMENT"
REVIEW = "REVIEW"
STAGE_CAPABILITY = {IMPLEMENT: "code", REVIEW: "review"}
DEFAULT_PROVIDER_ORDER = catalog_names()  # catalog rank only tie-breaks project-registered providers
DEFAULT_PRIORITY = 100
PROVIDER_FAILURE_EVENT = "provider.failure"
PROVIDER_SELECTION_EVENT = "provider.selection"
PROVIDER_USED_EVENT = "provider.used"
PROVIDER_NO_PROGRESS_EVENT = "provider.no_progress"
PROVIDER_WORKSPACE_INTEGRITY_EVENT = "provider.workspace_integrity_failure"
ALL_IMPLEMENTATION_PROVIDERS_NO_PROGRESS = "all_implementation_providers_no_progress"
ALL_IMPLEMENTATION_PROVIDERS_EXHAUSTED = "all_implementation_providers_exhausted"
ALL_IMPLEMENTATION_PROVIDERS_FAILED = "all_implementation_providers_failed"
NO_COMPATIBLE_IMPLEMENTATION_PROVIDER = "no_compatible_implementation_provider"
NO_PROVIDER_WITH_SKILL_EVIDENCE = "no_provider_with_required_skill_evidence"
NO_PROVIDER_SATISFIED_CAPABILITY_POLICY = "no_provider_satisfied_capability_policy"
POOL_EXHAUSTED_REASONS = (
    ALL_IMPLEMENTATION_PROVIDERS_NO_PROGRESS,
    ALL_IMPLEMENTATION_PROVIDERS_EXHAUSTED,
    ALL_IMPLEMENTATION_PROVIDERS_FAILED,
)
_CAPACITY_OUTCOMES = frozenset(
    {
        "quota_rate_limit",
        PROVIDER_UNAVAILABLE,
        "authentication_failure",
        "provider_permission_denied",
        "transient_provider_failure",
        "provider_failure",
    }
)
_TEMPORARY_CAPACITY_OUTCOMES = frozenset({"quota_rate_limit", "transient_provider_failure", PROVIDER_TIMEOUT})
TASK_ALREADY_SATISFIED = "task_already_satisfied"


def provider_wide_outcomes() -> frozenset[str]:
    """Failure reasons that rest the provider for every task, not just the task that hit them."""
    return _CAPACITY_OUTCOMES | {REPEATED_NO_PROGRESS}


def _failure_applies_to_stage(payload: dict[str, object], stage: str, *, shared_quota: bool) -> bool:
    recorded_stage = payload.get("stage")
    return recorded_stage == stage or (
        shared_quota and recorded_stage in (IMPLEMENT, REVIEW) and payload.get("reason") == "quota_rate_limit"
    )


def _shared_quota_applies(store: Store, task_id: str | None, project: Path | None) -> bool:
    from .config import load_config
    from .exact_delivery import project_root
    from .provider_operations import delivery_operation_required

    root = project_root(store, project)
    if not task_id or root is None:
        return False
    try:
        return delivery_operation_required(store, root, task_id, governance_profile=load_config(root).governance_profile)
    except (ValueError, OSError, GitError):
        return False


def _governed_review_problem(
    store: Store, task_id: str, adapter: RuntimeCommandAdapter, project: Path | None, candidate_sha: str | None,
    *, variants: list[RuntimeCommandAdapter] | None = None,
) -> str | None:
    """Project provider identity while leaving role authority and retries to reservation."""
    from .config import load_config
    from .exact_delivery import project_root
    from .provider_operations import OperationRefusal, delivery_operation_required
    from .provider_review_operations import require_review_dispatch_independence

    root = project_root(store, project)
    if root is None:
        return None
    candidate = store.latest_candidate(task_id)
    if candidate is None and candidate_sha is None:
        return None
    try:
        if not delivery_operation_required(store, root, task_id, governance_profile=load_config(root).governance_profile):
            return None
        if candidate is None or (candidate_sha is not None and candidate_sha != candidate["sha"]):
            return "operation_candidate_changed"
        if is_provider_paused(store, adapter.name):
            return "paused_by_operator"
        if adapter.denied:
            return "not_authorized"
        check_variants = variants
        if check_variants is None:
            models_fn = getattr(adapter, "models_for_role", None)
            configured_models = models_fn(REVIEW) if callable(models_fn) else ()
            check_variants = [adapter.with_model(m, "review") for m in configured_models] if configured_models else None
        if check_variants is not None:
            if not check_variants:
                return "operation_review_not_independent"
            first_error: str | None = None
            for variant in check_variants:
                v_cmd = command_snapshot(variant.name, variant.command_for("review"), variant.identity_commands("review"))
                try:
                    require_review_dispatch_independence(
                        store, root, task_id, str(candidate["sha"]), v_cmd, adapter=variant, launch_cwd=root,
                    )
                    return None
                except OperationRefusal as exc:
                    if first_error is None:
                        first_error = exc.code
            return first_error
        command = command_snapshot(adapter.name, adapter.command_for("review"), adapter.identity_commands("review"))
        # Match retained readiness from the current project. Dispatch must still prove the actual review checkout.
        require_review_dispatch_independence(store, root, task_id, str(candidate["sha"]), command, adapter=adapter, launch_cwd=root)
    except OperationRefusal as exc:
        return exc.code
    except (ValueError, OSError, GitError):
        return "operation_review_inputs_unavailable"
    return None


def _last_answered_review(store: Store, task_id: str, provider: str, cleared: float) -> float:
    rows = store.conn.execute(
        "SELECT payload, created_at FROM audit_events WHERE event_type=? AND created_at>? ORDER BY created_at DESC, rowid DESC",
        (PROVIDER_USED_EVENT, cleared),
    )
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if (isinstance(payload, dict) and payload.get("stage") == REVIEW and payload.get("provider") == provider
                and payload.get("task_id") == task_id and payload.get("outcome") == "ANSWERED"):
            return float(row["created_at"])
    return 0.0


def _is_workspace_mutation_reason(reason: str | None) -> bool:
    return bool(reason) and EXTERNAL_WORKSPACE_MUTATION in str(reason)


@dataclass(frozen=True)
class Verdict:
    provider: str
    eligible: bool
    reason: str
    capacity_retry_at: float | None = None
    live_acceptance_blocked: bool = False

    def to_dict(self) -> dict[str, object]:
        return {"provider": self.provider, "eligible": self.eligible, "reason": self.reason}


@dataclass(frozen=True)
class _RecentProviderFailure:
    reason: str
    detail: str
    event_id: str
    retry_at: float


class ProviderLog:
    """Writes provider decisions to stderr (keeps --json stdout clean) and remembers them for reports."""

    def __init__(self, stream: Any = None, echo: bool = True, on_line: Callable[[str], None] | None = None):
        self.lines: list[str] = []
        self._stream = stream
        self._echo = echo
        self._on_line = on_line

    def __call__(self, message: str) -> None:
        self.lines.append(message)
        if self._echo:
            print(f"[stagemesh] {message}", file=self._stream or sys.stderr, flush=True)
        if self._on_line is not None:
            self._on_line(message)

    def set_on_line(self, on_line: Callable[[str], None] | None) -> None:
        self._on_line = on_line


def describe_verdicts(verdicts: list[Verdict]) -> str:
    return "; ".join(f"{v.provider}: {v.reason}" for v in verdicts) or "no providers configured"


def _optional_live_acceptance_reason(reason: str) -> bool:
    return reason.startswith("live_acceptance_unproven") or reason.startswith("live_acceptance_stale")


def _stage_capacity(adapter: RuntimeCommandAdapter, capability: str) -> str:
    """Capacity of the command the provider would run for this stage; adapters without stage commands use their one command."""
    check = getattr(adapter, "check_stage_capacity", None)
    return check(capability) if check is not None else adapter.check_capacity()


def _capacity_reason(adapter: RuntimeCommandAdapter, capacity: str, capability: str = "code") -> str:
    command = adapter.command_for(capability) if hasattr(adapter, "command_for") else adapter.command
    executable = command[0] if command else ""
    if capacity == CapacityKind.UNKNOWN:
        return f"cli_not_installed: '{executable}' is not callable on PATH"
    if capacity == CapacityKind.PERMISSION:
        if adapter.name.casefold() == "agy":
            return (
                "provider_permission_denied: configure AGY with an explicit project-scoped --settings permissions file; "
                "StageMesh will not use the dangerous permission bypass"
            )
        return "provider_permission_denied: command refused unattended permissions"
    if capacity == CapacityKind.AUTH:
        return "authentication_failure: provider command is not authenticated"
    if capacity == CapacityKind.CAPACITY:
        return "provider_unavailable: provider reports no capacity"
    return f"command_unavailable: {capacity}"


def default_pools(
    names: list[str],
    stage_routes: dict[str, str],
    explicit: dict[str, tuple[str, ...]],
    single_agent_provider: str | None = None,
    routing_mode: str = RoutingMode.STAGED,
    *,
    capable: dict[str, set[str]] | None = None,
    priorities: dict[str, int] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Explicit pools are exact. Otherwise a routed provider is tried first and every other provider is a fallback.

    Default order is (priority, built-in rank, name), so with no priorities it is codex, claude, grok, then custom providers
    alphabetically. `capable` (stage -> provider names) keeps providers out of stages they do not serve.
    """
    priorities = priorities or {}

    def rank(name: str) -> tuple[int, int, str]:
        builtin = DEFAULT_PROVIDER_ORDER.index(name) if name in DEFAULT_PROVIDER_ORDER else len(DEFAULT_PROVIDER_ORDER)
        return (priorities.get(name, DEFAULT_PRIORITY), builtin, name)

    pools: dict[str, tuple[str, ...]] = {}
    for stage in (IMPLEMENT, REVIEW):
        eligible_names = [n for n in names if capable is None or n in capable.get(stage, set(names))]
        ordered = sorted(eligible_names, key=rank)
        if stage in explicit:
            pools[stage] = tuple(n for n in explicit[stage] if n in eligible_names)
        elif routing_mode == RoutingMode.SINGLE_AGENT and single_agent_provider:
            pools[stage] = (single_agent_provider,)
        else:
            routed = stage_routes.get(stage)
            pools[stage] = tuple(([routed] if routed else []) + [n for n in ordered if n != routed])
    return pools


def configured_stage_pools(
    config: StageMeshConfig, adapters: list[RuntimeCommandAdapter], *, priorities: dict[str, int] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Resolve stage capabilities and routing from the same project configuration."""
    if priorities is None:
        priorities = {name: spec.priority for name, spec in config.provider_specs.items() if spec.priority is not None}
    capable = {
        stage: {adapter.name for adapter in adapters if capability in adapter.capabilities}
        for stage, capability in STAGE_CAPABILITY.items()
    }
    return default_pools(
        [adapter.name for adapter in adapters], config.stage_routes, config.provider_pools,
        config.single_agent_provider, config.routing_mode, capable=capable, priorities=priorities,
    )


def _failure_cooldown_seconds(reason: str, configured: float) -> float:
    if (
        _is_workspace_mutation_reason(reason)
        or reason == "malformed_review_output"
        or reason == "provider_event_response_missing"
        or reason.startswith(CAPABILITY_EVIDENCE_MISSING + ":")
        or reason.startswith(CAPABILITY_POLICY_VIOLATION + ":")
    ):
        return 0.0
    if reason == "quota_rate_limit":
        return max(configured, DEFAULT_QUOTA_COOLDOWN_SECONDS)
    return configured


def approved_implementation_work(
    store: Store, project: Path, task_id: str, *, baseline_sha: str | None = None,
) -> bool:
    """Check whether the existing approval permits work before independent review."""
    from .spec_planning import BOUNDARY_PICKUP, check_accountable_approval
    from .workload_preflight import WorkloadPreflightError, require_frozen_workload_selection

    task = store.get_task(task_id)
    if task is None or task["stage"] not in {"PLAN", IMPLEMENT, "VALIDATE"}:
        return False
    candidate = store.latest_candidate(task_id) if task["stage"] == "VALIDATE" else None
    if task["stage"] == "VALIDATE" and candidate is None:
        return False
    try:
        require_frozen_workload_selection(project, store, task_id)
    except WorkloadPreflightError:
        return False
    decision = check_accountable_approval(
        store, project, task_id, BOUNDARY_PICKUP, baseline_sha=baseline_sha,
        candidate_sha=str(candidate["sha"]) if candidate is not None else None, record_refusal=False,
    )
    return decision is not None and decision.allowed


class ProviderPool:
    def __init__(
        self,
        adapters: list[RuntimeCommandAdapter],
        pools: dict[str, tuple[str, ...]],
        *,
        require_independent: bool = True,
        cooldown_seconds: float = DEFAULT_FAILURE_COOLDOWN_SECONDS,
        log: ProviderLog | None = None,
        policy: str = "round_robin",
        weights: dict[str, int] | None = None,
        priorities: dict[str, int] | None = None,
        limiter: ProviderLimiter | None = None,
        active_selections: dict[tuple[str, str], int] | None = None,
        selection_lock: threading.Lock | None = None,
        require_live_acceptance: bool = False,
        live_acceptance_ttl_seconds: float | None = None,
        block_unproven: bool = True,
        project: Path | None = None,
        allow_same_provider_model_independence: bool = False,
    ):
        self.project = project
        self.allow_same_provider_model_independence = allow_same_provider_model_independence
        if policy not in SELECTION_POLICIES:
            raise ValueError(f"unknown provider selection policy: {policy}")
        self.policy = policy
        self.weights = weights or {}
        self.priorities = priorities or {}
        self.require_live_acceptance = require_live_acceptance
        self.live_acceptance_ttl_seconds = live_acceptance_ttl_seconds
        self.block_unproven = block_unproven  # False: only a recorded live failure skips a provider
        self._reasons: dict[tuple[str, str], str] = {}
        self.adapters = {adapter.name: adapter for adapter in adapters}
        self.pools = pools
        self.require_independent = require_independent
        self.cooldown_seconds = cooldown_seconds
        self.log = log or ProviderLog()
        self.limiter = limiter  # set under parallel execution: per-provider slots and provider-wide cooldown
        self._selection_lock = selection_lock or threading.Lock()
        self._active_selections = active_selections if active_selections is not None else {}

    def pool(self, stage: str) -> tuple[str, ...]:
        return self.pools.get(stage, ())

    def _model_routing_enabled(self) -> bool:
        return self.allow_same_provider_model_independence or any(
            bool(getattr(adapter, "models", ()) or getattr(adapter, "role_models", ()))
            for adapter in self.adapters.values()
        )

    def cooling_models(self, store: Store, provider: str, stage: str) -> set[str]:
        """Canonical model IDs currently cooled down for this provider+stage due to model-specific failures."""
        now = time.time()
        cleared = cleared_at(store, provider)
        adapter = self.adapters.get(provider)
        aliases = adapter.alias_map() if adapter is not None and hasattr(adapter, "alias_map") else {}
        cooled: set[str] = set()
        rows = store.conn.execute(
            "SELECT payload, created_at FROM audit_events WHERE event_type=? AND created_at>? ORDER BY created_at DESC, rowid DESC",
            (PROVIDER_FAILURE_EVENT, cleared),
        )
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if (
                not isinstance(payload, dict)
                or payload.get("provider") != provider
                or payload.get("reason") != MODEL_UNAVAILABLE
            ):
                continue
            model = payload.get("model")
            if not isinstance(model, str) or not model.strip():
                continue
            cooldown = _failure_cooldown_seconds(MODEL_UNAVAILABLE, self.cooldown_seconds)
            if cooldown <= 0:
                continue
            retry_at = retry_deadline(payload, float(row["created_at"]), cooldown)
            if now >= retry_at:
                continue
            norm = canonical_model_id(model, aliases)
            if norm is not None:
                cooled.add(norm)
        return cooled

    def eligible_model_adapters(
        self,
        store: Store,
        stage: str,
        adapter: RuntimeCommandAdapter,
        *,
        role: str | None = None,
        exclude_models: tuple[str, ...] = (),
    ) -> list[RuntimeCommandAdapter]:
        """Expand an adapter into ordered model-pinned variants, skipping cooled or excluded models."""
        models_fn = getattr(adapter, "models_for_role", None)
        configured = models_fn(role or stage) if callable(models_fn) else ()
        if not configured:
            return [adapter]
        aliases = adapter.alias_map() if hasattr(adapter, "alias_map") else {}
        cooled = self.cooling_models(store, adapter.name, stage)
        excluded = {
            norm for item in exclude_models
            if (norm := canonical_model_id(item, aliases)) is not None
        }
        capability = STAGE_CAPABILITY[stage]
        variants: list[RuntimeCommandAdapter] = []
        seen: set[str] = set()
        for model in configured:
            norm = canonical_model_id(model, aliases)
            if norm is None or norm in cooled or norm in excluded or norm in seen:
                continue
            seen.add(norm)
            variant = adapter.with_model(model, capability)
            if self._live_acceptance_problem(store, variant, capability):
                continue
            variants.append(variant)
        return variants

    def _filter_variants_against_frozen_role(
        self,
        variants: list[RuntimeCommandAdapter],
        frozen_role: dict[str, object],
        provider_name: str,
    ) -> list[RuntimeCommandAdapter]:
        """Keep only reviewer variants authorized and distinct under a prior role's frozen policy."""
        from .review import _valid_role_model_policy

        pol = _valid_role_model_policy(frozen_role.get("model_policy"), provider_name)
        if pol is None:
            return []
        frozen_allowed, frozen_aliases = pol
        frozen_eff = frozen_role.get("verified_effective_model")
        if not isinstance(frozen_eff, str) or not frozen_eff.strip():
            return []
        frozen_req = frozen_role.get("requested_model")
        frozen_req_s = frozen_req if isinstance(frozen_req, str) else None
        kept: list[RuntimeCommandAdapter] = []
        for variant in variants:
            cand_req = variant.requested_model_for("review") if hasattr(variant, "requested_model_for") else None
            if not isinstance(cand_req, str) or not cand_req.strip():
                continue
            ok, _ = models_are_distinct(
                frozen_req_s,
                frozen_eff,
                cand_req,
                cand_req,
                aliases=frozen_aliases,
                require_verified_effective=True,
                authorized_models=frozen_allowed,
            )
            if ok:
                kept.append(variant)
        return kept

    def _same_provider_models_available(
        self,
        store: Store,
        task_id: str | None,
        adapter: RuntimeCommandAdapter,
        implementer_adapter: RuntimeCommandAdapter | None,
        candidate_sha: str | None,
    ) -> tuple[bool, str, list[RuntimeCommandAdapter]]:
        if not self.allow_same_provider_model_independence:
            return False, "not_independent: same-provider model independence is not authorized", []
        excluded: list[str] = []
        frozen: dict[str, object] | None = None
        if task_id is not None and candidate_sha is not None:
            frozen = implementation_identity(store, task_id, candidate_sha)
            if frozen is None:
                return False, "not_independent: candidate implementation identity is missing", []
            from .review import _valid_role_model_policy

            if _valid_role_model_policy(frozen.get("model_policy"), adapter.name) is None:
                return False, "not_independent: candidate implementation lacks authorized same-provider model policy", []
            if not isinstance(frozen.get("verified_effective_model"), str) or not str(frozen.get("verified_effective_model")).strip():
                return False, "not_independent: candidate implementation lacks verified effective model", []
            for key in ("requested_model", "verified_effective_model"):
                val = frozen.get(key)
                if isinstance(val, str) and val:
                    excluded.append(val)
        if frozen is None and implementer_adapter is not None and hasattr(implementer_adapter, "requested_model_for"):
            req = implementer_adapter.requested_model_for("code")
            if req:
                excluded.append(req)
        variants = self.eligible_model_adapters(store, REVIEW, adapter, exclude_models=tuple(excluded))
        if frozen is not None:
            variants = self._filter_variants_against_frozen_role(variants, frozen, adapter.name)
        if not variants:
            return False, "not_independent: no distinct authorized model available on the same provider", []
        if not getattr(adapter, "models", ()) and not getattr(adapter, "role_models", ()):
            # Single-command stage override: still require distinct non-aliased models
            rev_req = adapter.requested_model_for("review") if hasattr(adapter, "requested_model_for") else None
            impl_req = excluded[0] if excluded else None
            aliases = adapter.alias_map() if hasattr(adapter, "alias_map") else {}
            distinct, reason = models_are_distinct(
                impl_req, None, rev_req, None, aliases=aliases, require_verified_effective=False,
            )
            if not distinct:
                return False, f"not_independent: {reason}", []
        return True, "eligible", variants

    def evaluate(
        self, store: Store, stage: str, task_id: str | None = None, implementer: str | None = None,
        *, project: Path | None = None, candidate_sha: str | None = None, role: str | None = None,
    ) -> list[Verdict]:
        """One verdict per pool member, in pool order, saying why it is or is not usable right now."""
        from .workload_preflight import require_frozen_workload_selection

        authority_project = project if project is not None else self.project

        def check_authority() -> None:
            if authority_project is not None and task_id is not None:
                require_frozen_workload_selection(authority_project, store, task_id)

        def stage_capacity(adapter: RuntimeCommandAdapter, capability: str) -> str:
            check_authority()
            result = _stage_capacity(adapter, capability)
            check_authority()
            return result

        capability = STAGE_CAPABILITY[stage]
        shared_quota = _shared_quota_applies(store, task_id, authority_project)
        implementer_adapter = self.adapters.get(implementer) if implementer else None
        verdicts: list[Verdict] = []
        for name in self.pool(stage):
            check_authority()
            adapter = self.adapters.get(name)
            if adapter is None:
                verdicts.append(Verdict(name, False, "not_configured: no command configured for this provider"))
            elif is_provider_paused(store, name):
                verdicts.append(
                    Verdict(
                        name,
                        False,
                        f"paused_by_operator: paused by operator; resume: stagemesh provider resume {name}",
                    )
                )
            elif getattr(adapter, "denied", None):
                verdicts.append(Verdict(name, False, f"not_authorized: {adapter.denied}"))
            elif capability not in adapter.capabilities:
                verdicts.append(Verdict(name, False, f"missing_capability: does not support '{capability}'"))
            elif (capacity := stage_capacity(adapter, capability)) != CapacityKind.AVAILABLE:
                verdicts.append(Verdict(name, False, _capacity_reason(adapter, capacity, capability)))
            else:
                check_authority()
                cooldown = self._cooldown_verdict(
                    store, stage, task_id, adapter, shared_quota=shared_quota,
                    refresh_capacity=stage_capacity,
                )
                if cooldown is not None:
                    verdicts.append(cooldown)
                elif live_problem := self._stage_live_acceptance_problem(store, stage, adapter, capability, role=role):
                    verdicts.append(Verdict(name, False, live_problem, live_acceptance_blocked=True))
                elif stage == REVIEW and self.require_independent and implementer and (
                    adapter.name.casefold() == implementer.casefold() and self._model_routing_enabled()
                ):
                    ok_same, same_reason, same_variants = self._same_provider_models_available(
                        store, task_id, adapter, implementer_adapter, candidate_sha,
                    )
                    if not ok_same:
                        verdicts.append(Verdict(name, False, same_reason))
                    elif (
                        task_id is not None
                        and (problem := _governed_review_problem(
                            store, task_id, adapter, authority_project, candidate_sha, variants=same_variants,
                        ))
                    ):
                        verdicts.append(Verdict(name, False, problem))
                    else:
                        verdicts.append(Verdict(name, True, "eligible"))
                elif stage == REVIEW and self.require_independent and implementer and _same(adapter, implementer, implementer_adapter):
                    verdicts.append(Verdict(name, False, "not_independent: uses the implementation command identity"))
                elif (stage == REVIEW and task_id is not None and (implementer is not None or candidate_sha is not None)
                        and (problem := _governed_review_problem(
                            store,
                            task_id,
                            adapter,
                            authority_project,
                            candidate_sha,
                            variants=(
                                self.eligible_model_adapters(store, REVIEW, adapter, role=role)
                                if (self._model_routing_enabled() and (getattr(adapter, "models", ()) or getattr(adapter, "role_models", ())))
                                else None
                            ),
                        ))):
                    verdicts.append(Verdict(name, False, problem))
                else:
                    verdicts.append(Verdict(name, True, "eligible"))
        if stage == IMPLEMENT and task_id is not None:
            verdicts = self._apply_recovery_switch(store, task_id, verdicts)
        return verdicts

    def _live_acceptance_problem(self, store: Store, adapter: RuntimeCommandAdapter, capability: str) -> str | None:
        if not self.require_live_acceptance:
            return None
        ok, reason = live_provider_readiness(
            store, adapter.name, capability, ttl_seconds=self.live_acceptance_ttl_seconds, adapter=adapter,
        )
        if not ok and (self.block_unproven or not _optional_live_acceptance_reason(reason)):
            return reason
        return None

    def _stage_live_acceptance_problem(
        self, store: Store, stage: str, adapter: RuntimeCommandAdapter, capability: str, *, role: str | None = None,
    ) -> str | None:
        """Check live acceptance on expanded model variants when model routing is configured."""
        if not self.require_live_acceptance:
            return None
        models_fn = getattr(adapter, "models_for_role", None)
        configured = models_fn(role or stage) if callable(models_fn) else ()
        if not configured:
            return self._live_acceptance_problem(store, adapter, capability)
        first_problem: str | None = None
        for model in configured:
            variant = adapter.with_model(model, capability)
            problem = self._live_acceptance_problem(store, variant, capability)
            if problem is None:
                return None
            if first_problem is None:
                first_problem = problem
        return first_problem

    @staticmethod
    def _apply_recovery_switch(store: Store, task_id: str, verdicts: list[Verdict]) -> list[Verdict]:
        """After an exhausted remediation budget the next attempt goes to a different provider, if another one is usable."""
        from .remediation_recovery import avoided_providers

        avoid = avoided_providers(store, task_id)
        if not avoid or not any(v.eligible and v.provider not in avoid for v in verdicts):
            return verdicts
        return [
            Verdict(v.provider, False, "recovery_switch: the previous attempts by this provider did not resolve the findings") if v.eligible and v.provider in avoid else v
            for v in verdicts
        ]

    def _cooldown_verdict(
        self, store: Store, stage: str, task_id: str | None, adapter: RuntimeCommandAdapter,
        *, shared_quota: bool, refresh_capacity: Callable[[RuntimeCommandAdapter, str], str] | None = None,
    ) -> Verdict | None:
        """Use the same controlling cooldown for selection, reports and retry scheduling."""
        provider = adapter.name
        cooling = self.limiter.cooling(provider) if self.limiter is not None else None
        limiter_retry_at = (
            self.limiter.temporary_retry_at(provider) if cooling is not None and self.limiter is not None else None
        )
        if cooling is not None and limiter_retry_at is None:
            return Verdict(provider, False, cooling)

        recent = self._recent_failure(store, stage, task_id, adapter, shared_quota=shared_quota)
        if (recent is not None and recent.reason == PROVIDER_UNAVAILABLE and refresh_capacity is not None
                and refresh_capacity(adapter, STAGE_CAPABILITY[stage]) == CapacityKind.AVAILABLE):
            record_provider_availability(store, provider, stage, recent.event_id)
            recent = self._recent_failure(store, stage, task_id, adapter, shared_quota=shared_quota)
        if recent is not None:
            retry_at = recent.retry_at if recent.reason in _TEMPORARY_CAPACITY_OUTCOMES else None
            if limiter_retry_at is None or retry_at is None or retry_at > limiter_retry_at:
                return Verdict(provider, False, recent.detail, retry_at)
        return Verdict(provider, False, cooling, limiter_retry_at) if cooling is not None else None

    def _recent_failure(
        self, store: Store, stage: str, task_id: str | None, adapter: RuntimeCommandAdapter, *, shared_quota: bool,
    ) -> _RecentProviderFailure | None:
        provider = adapter.name
        now = time.time()
        cleared = cleared_at(store, provider)
        wide = provider_wide_outcomes()
        recovered_at = _last_answered_review(store, task_id, provider, cleared) if stage == REVIEW and task_id is not None else 0.0
        requalified_at = None
        temporary: _RecentProviderFailure | None = None
        rows = store.conn.execute(
            "SELECT rowid AS sequence, id, payload, created_at FROM audit_events "
            "WHERE event_type=? AND created_at>? ORDER BY created_at DESC, rowid DESC",
            (PROVIDER_FAILURE_EVENT, cleared),
        )
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if (not isinstance(payload, dict) or payload.get("provider") != provider
                    or not _failure_applies_to_stage(payload, stage, shared_quota=shared_quota)):
                continue
            reason = str(payload.get("reason") or "provider_failure")
            if reason == MODEL_UNAVAILABLE:
                models_fn = getattr(adapter, "models_for_role", None)
                configured_models = models_fn(stage) if callable(models_fn) else ()
                if configured_models:
                    # Model-specific failure only blocks the provider if every configured model is cooled down.
                    aliases = adapter.alias_map() if hasattr(adapter, "alias_map") else {}
                    cooled = self.cooling_models(store, provider, stage)
                    if any(canonical_model_id(m, aliases) not in cooled for m in configured_models):
                        continue
            if reason not in wide and reason != MODEL_UNAVAILABLE and (task_id is None or payload.get("task_id") != task_id):
                continue
            if reason not in wide and reason != PROVIDER_TIMEOUT and row["created_at"] <= recovered_at:
                continue
            age = int(now - row["created_at"])
            cooldown = _failure_cooldown_seconds(reason, self.cooldown_seconds)
            if cooldown <= 0:
                continue
            retry_at = retry_deadline(payload, float(row["created_at"]), cooldown)
            if now >= retry_at:
                continue
            if reason == PROVIDER_UNAVAILABLE and row["sequence"] <= unavailable_recovery_cutoff(store, provider, stage):
                continue
            if reason == PROVIDER_QUALIFICATION_COMMAND_CHANGED:
                if requalified_at is None:
                    requalified_at = self._requalified_at(store, adapter, stage)
                if requalified_at > row["created_at"]:
                    continue
            if reason in wide:
                detail = (
                    f"provider_cooldown: {reason} {age}s ago (cooldown {int(cooldown)}s, {max(0, int(retry_at - now))}s left; "
                    f"clear: stagemesh cooldown clear {provider})"
                )
            else:
                detail = f"recent_failure: {reason} {age}s ago (cooldown {int(cooldown)}s)"
            failure = _RecentProviderFailure(reason, detail, str(row["id"]), retry_at)
            if reason not in _TEMPORARY_CAPACITY_OUTCOMES:
                return failure
            if temporary is None or failure.retry_at > temporary.retry_at:
                temporary = failure
        return temporary

    def _requalified_at(self, store: Store, adapter: RuntimeCommandAdapter, stage: str) -> float:
        from .provider_operations import OperationRefusal

        try:
            evidence = require_dispatch_readiness(
                store, adapter.name, STAGE_CAPABILITY[stage], adapter=adapter,
                ttl_seconds=self.live_acceptance_ttl_seconds,
            )
        except OperationRefusal:
            return 0.0
        return float(evidence["checked_at"])

    def next_retry_at(self, store: Store, stage: str, task_id: str, implementer: str | None = None) -> float | None:
        """Earliest known temporary outage deadline for a usable provider in this task's pool.

        Missing tools, authentication, malformed responses and no-progress are not temporary
        capacity waits. A reviewer must still be independent when its capacity returns.
        """
        capability = STAGE_CAPABILITY.get(stage)
        if capability is None:
            return None
        deadlines = []
        shared_quota = _shared_quota_applies(store, task_id, self.project)
        implementer_adapter = self.adapters.get(implementer) if implementer else None
        for name in self.pool(stage):
            adapter = self.adapters.get(name)
            if adapter is None or adapter.denied or is_provider_paused(store, name):
                continue
            cooldown = self._cooldown_verdict(store, stage, task_id, adapter, shared_quota=shared_quota)
            if cooldown is None or cooldown.capacity_retry_at is None:
                continue
            if capability not in adapter.capabilities or _stage_capacity(adapter, capability) != CapacityKind.AVAILABLE:
                continue
            if stage == REVIEW:
                if self.require_independent and implementer and _same(adapter, implementer, implementer_adapter):
                    continue
                if _governed_review_problem(store, task_id, adapter, self.project, None) is not None:
                    continue
            deadlines.append(cooldown.capacity_retry_at)
        return min(deadlines, default=None)

    def record_failure(
        self,
        store: Store,
        stage: str,
        task_id: str,
        provider: str,
        reason: str,
        *,
        model: str | None = None,
        provider_output: str | None = None,
        retry_after: str | None = None,
        next_provider: str | None = None,
    ) -> None:
        payload: dict[str, object] = {"task_id": task_id, "stage": stage, "provider": provider, "reason": reason[:300]}
        payload["retry_at"] = time.time() + _failure_cooldown_seconds(reason, self.cooldown_seconds)
        scope = failure_scope(reason)
        if scope is not None:
            payload["failure_scope"] = scope
        if model:
            payload["model"] = model
        if provider_output:
            payload["provider_output"] = sanitize_provider_output(provider_output)
        if retry_after:
            payload["retry_after"] = retry_after[:120]
        if next_provider:
            payload["next_provider"] = next_provider
        store.add_audit_event(PROVIDER_FAILURE_EVENT, payload)

    def record_no_progress(
        self,
        store: Store,
        stage: str,
        task_id: str,
        provider: str,
        *,
        next_provider: str | None,
        sequence: list[str],
        provider_output: str | None = None,
    ) -> None:
        """A successful invocation that changed nothing while the task is still unproven. Not a failure cooldown."""
        store.add_audit_event(
            PROVIDER_NO_PROGRESS_EVENT,
            {
                "task_id": task_id,
                "stage": stage,
                "provider": provider,
                "result": NO_IMPLEMENTATION_CHANGE,
                "classification": "no_progress",
                "task_unresolved": True,
                "next_provider": next_provider,
                "sequence": list(sequence),
                **({"provider_output": sanitize_provider_output(provider_output)} if provider_output else {}),
            },
        )
        if no_progress_streak(store, provider) >= NO_PROGRESS_THRESHOLD:
            # Rest the provider (not the task): selection skips it for the cooldown and the other providers keep working.
            self.record_failure(
                store, stage, task_id, provider, REPEATED_NO_PROGRESS,
                provider_output=f"{NO_PROGRESS_THRESHOLD} consecutive invocations changed nothing",
            )

    def record_workspace_integrity_failure(
        self,
        store: Store,
        stage: str,
        task_id: str,
        provider: str,
        *,
        next_provider: str | None,
    ) -> None:
        """Attribute a provider HEAD rewrite without entering the provider cooldown stream."""
        store.add_audit_event(
            PROVIDER_WORKSPACE_INTEGRITY_EVENT,
            {
                "task_id": task_id,
                "stage": stage,
                "provider": provider,
                "reason": EXTERNAL_WORKSPACE_MUTATION,
                "classification": "workspace_integrity",
                "candidate_produced": False,
                "next_provider": next_provider,
            },
        )

    def kind(self, name: str) -> str:
        return "catalog provider" if name in DEFAULT_PROVIDER_ORDER else "custom provider"

    def registry_line(self) -> str:
        stage_of = {"code": "IMPLEMENT", "review": "REVIEW"}
        entries = []
        for name, adapter in self.adapters.items():
            stages = "+".join(sorted(stage_of[c] for c in adapter.capabilities if c in stage_of)) or "none"
            entries.append(
                f"{name} ({'catalog' if name in DEFAULT_PROVIDER_ORDER else 'custom'}; {stages}; "
                f"priority {self.priorities.get(name, DEFAULT_PRIORITY)}; weight {self.weights.get(name, 1)})"
            )
        return ", ".join(entries) or "(empty)"

    def announce(self, store: Store, stage: str, task_id: str | None, verdicts: list[Verdict], note: str = "") -> list[RuntimeCommandAdapter]:
        eligible = [self.adapters[v.provider] for v in verdicts if v.eligible]
        self.log(f"stage {stage} starting{f' for task {task_id}' if task_id else ''}{note}")
        self.log(f"  provider registry: {self.registry_line()}")
        self.log(f"  selection policy: {self.policy}")
        self.log(f"  provider pool considered: {', '.join(self.pool(stage)) or '(empty)'}")
        for verdict in verdicts:
            if not verdict.eligible:
                self.log(f"  skipped {verdict.provider}: {verdict.reason}")
        self.log(f"  eligible providers: {', '.join(a.name for a in eligible) or '(none)'}")
        ordered, reasons = self.order(store, stage, eligible)
        self._reasons = {key: value for key, value in self._reasons.items() if key[0] != stage}
        for name, why in reasons.items():
            self._reasons[(stage, name)] = why
        if ordered:
            self.log(f"  selection order ({self.policy}): {' > '.join(a.name for a in ordered)}")
            self.log(f"  preferred provider: {ordered[0].name} ({self.kind(ordered[0].name)}) because {reasons[ordered[0].name]}")
        store.add_audit_event(
            PROVIDER_SELECTION_EVENT,
            {
                "task_id": task_id,
                "stage": stage,
                "policy": self.policy,
                "order": [a.name for a in ordered],
                "verdicts": [v.to_dict() for v in verdicts],
            },
        )
        return ordered

    def why(self, stage: str, name: str, first: bool) -> str:
        if not first:
            return "fallback after the preferred provider failed"
        return self._reasons.get((stage, name), self.policy)

    def uses(self, store: Store, stage: str) -> list[tuple[str, float]]:
        """Chronological (provider, time) records of providers that actually answered for this stage."""
        rows = store.conn.execute(
            "SELECT payload, created_at FROM audit_events WHERE event_type=? ORDER BY created_at, rowid",
            (PROVIDER_USED_EVENT,),
        ).fetchall()
        used: list[tuple[str, float]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if payload.get("stage") == stage and isinstance(payload.get("provider"), str):
                used.append((payload["provider"], row["created_at"]))
        return used

    def record_use(self, store: Store, stage: str, task_id: str, provider: str, outcome: str) -> None:
        store.add_audit_event(
            PROVIDER_USED_EVENT, {"task_id": task_id, "stage": stage, "provider": provider, "outcome": str(outcome)}
        )

    def _active_selection_counts(self, stage: str) -> dict[str, int]:
        return {name: count for (active_stage, name), count in self._active_selections.items() if active_stage == stage and count > 0}

    def reserve_next(self, store: Store, stage: str, eligible: list[RuntimeCommandAdapter]) -> RuntimeCommandAdapter | None:
        """Reserve the provider that should receive the next live attempt.

        Provider history is only recorded after a provider answers. Under concurrent queue runs that leaves a race where
        two fresh tasks can both choose the same first provider. This in-process reservation makes an in-flight selection
        visible to the next task before the provider finishes.
        """
        with self._selection_lock:
            ordered, reasons = self.order(store, stage, eligible, active_counts=self._active_selection_counts(stage))
            if not ordered:
                return None
            chosen = ordered[0]
            key = (stage, chosen.name)
            self._active_selections[key] = self._active_selections.get(key, 0) + 1
            for name, why in reasons.items():
                self._reasons[(stage, name)] = why
            return chosen

    def release_reservation(self, stage: str, provider: str) -> None:
        with self._selection_lock:
            key = (stage, provider)
            remaining = self._active_selections.get(key, 0) - 1
            if remaining > 0:
                self._active_selections[key] = remaining
            else:
                self._active_selections.pop(key, None)

    def order(
        self,
        store: Store,
        stage: str,
        eligible: list[RuntimeCommandAdapter],
        active_counts: dict[str, int] | None = None,
    ) -> tuple[list[RuntimeCommandAdapter], dict[str, str]]:
        """Rank eligible providers by the selection policy; the first is tried first and the rest are the fallback chain."""
        active_counts = active_counts or {}
        pool = list(self.pool(stage))
        index = {name: i for i, name in enumerate(pool)}
        base = sorted(eligible, key=lambda a: (self.priorities.get(a.name, DEFAULT_PRIORITY), index.get(a.name, len(pool))))
        reasons: dict[str, str] = {}
        if not base:
            return [], reasons
        def active_note(adapter: RuntimeCommandAdapter) -> str:
            count = active_counts.get(adapter.name, 0)
            return f"{count} active selection(s), " if count else ""
        if self.policy == "priority":
            ordered = sorted(base, key=lambda a: (active_counts.get(a.name, 0), self.priorities.get(a.name, DEFAULT_PRIORITY), index.get(a.name, len(pool))))
            for a in ordered:
                reasons[a.name] = f"priority: {active_note(a)}priority {self.priorities.get(a.name, DEFAULT_PRIORITY)}, pool position {index.get(a.name, -1) + 1}"
            return ordered, reasons
        uses = self.uses(store, stage)
        if self.policy == "round_robin":
            last = uses[-1][0] if uses else None
            start = pool.index(last) + 1 if last in pool else 0
            cycle = pool[start:] + pool[:start]
            by_name = {a.name: a for a in base}
            ordered = sorted([by_name[n] for n in cycle if n in by_name], key=lambda a: active_counts.get(a.name, 0))
            for a in ordered:
                reasons[a.name] = (
                    f"round_robin: {active_note(a)}previous {stage} provider was {last}, next eligible in pool order"
                    if last
                    else f"round_robin: {active_note(a)}first selection for this stage, pool order"
                )
            return ordered, reasons
        if self.policy == "least_recently_used":
            last_use: dict[str, float] = {}
            for name, when in uses:
                last_use[name] = when
            ordered = sorted(base, key=lambda a: (active_counts.get(a.name, 0), last_use.get(a.name, float("-inf"))))
            for a in ordered:
                reasons[a.name] = (
                    f"least_recently_used: {active_note(a)}never used for this stage"
                    if a.name not in last_use
                    else f"least_recently_used: {active_note(a)}last used {int(time.time() - last_use[a.name])}s ago"
                )
            return ordered, reasons
        counts: dict[str, int] = {}
        for name, _ in uses:
            counts[name] = counts.get(name, 0) + 1
        def weight(adapter: RuntimeCommandAdapter) -> int:
            return max(1, self.weights.get(adapter.name, 1))

        def score(adapter: RuntimeCommandAdapter) -> Fraction:
            return Fraction(counts.get(adapter.name, 0) + active_counts.get(adapter.name, 0) + 1, weight(adapter))
        ordered = sorted(base, key=score)  # stable: ties keep priority/pool order
        for a in ordered:
            reasons[a.name] = (
                f"weighted: weight {weight(a)}, {counts.get(a.name, 0)} prior use(s), {active_counts.get(a.name, 0)} active selection(s), score {score(a)} (lowest score first)"
            )
        return ordered, reasons

    def preflight(
        self, store: Store, task_id: str | None = None, *, implementation_only: bool = False,
    ) -> tuple[bool, str, list[Verdict], list[Verdict]]:
        """Can this configuration possibly implement AND independently review? Returns (ok, diagnostic, impl, review)."""
        impl = self.evaluate(store, IMPLEMENT, task_id)
        review = self.evaluate(store, REVIEW, task_id)
        implementers = [self.adapters[v.provider] for v in impl if v.eligible]
        reviewers = [self.adapters[v.provider] for v in review if v.eligible]
        if not implementers:
            return False, f"no implementation provider is available. IMPLEMENT pool: {describe_verdicts(impl)}", impl, review
        if not implementation_only and self.require_independent and not self._has_independent_pair(store, implementers, reviewers):
            def names(items: list[RuntimeCommandAdapter]) -> str:
                return ", ".join(adapter.name for adapter in items) or "none"
            message = (
                "independent review is required but cannot be satisfied: no eligible review command identity is distinct from any "
                f"eligible implementation command identity (not_independent). Eligible implementers: {names(implementers)}; eligible reviewers: "
                f"{names(reviewers)}. IMPLEMENT pool: {describe_verdicts(impl)}. REVIEW pool: {describe_verdicts(review)}. "
                "Configure a distinct review command/model identity, add another provider, or set routing.require_independent_review to false for diagnostics."
            )
            return (
                False,
                message,
                impl,
                review,
            )
        return True, "", impl, review

    def _has_independent_pair(
        self,
        store: Store,
        implementers: list[RuntimeCommandAdapter],
        reviewers: list[RuntimeCommandAdapter],
    ) -> bool:
        for i in implementers:
            for r in reviewers:
                if r.name.casefold() != i.name.casefold():
                    if _distinct(r, i):
                        return True
                    continue
                if self._model_routing_enabled():
                    if not self.allow_same_provider_model_independence:
                        continue
                    aliases = r.alias_map() if hasattr(r, "alias_map") else {}
                    i_models = self.eligible_model_adapters(store, IMPLEMENT, i)
                    r_models = self.eligible_model_adapters(store, REVIEW, r)
                    for im in i_models:
                        i_req = im.requested_model_for("code") if hasattr(im, "requested_model_for") else None
                        for rm in r_models:
                            r_req = rm.requested_model_for("review") if hasattr(rm, "requested_model_for") else None
                            if _distinct(rm, im):
                                distinct, _ = models_are_distinct(
                                    i_req, None, r_req, None, aliases=aliases, require_verified_effective=False,
                                )
                                if distinct:
                                    return True
                elif _distinct(r, i):
                    i_req = i.requested_model_for("code") if hasattr(i, "requested_model_for") else None
                    r_req = r.requested_model_for("review") if hasattr(r, "requested_model_for") else None
                    if i_req and r_req:
                        aliases = r.alias_map() if hasattr(r, "alias_map") else {}
                        distinct, _ = models_are_distinct(
                            i_req, None, r_req, None, aliases=aliases, require_verified_effective=False,
                        )
                        if not distinct:
                            continue
                    return True
        return False

    def preflight_capacity_retry_at(self, store: Store, impl: list[Verdict], review: list[Verdict]) -> float | None:
        """Earliest recorded deadline that could restore a configured preflight pair."""
        def ready_by(verdicts: list[Verdict], capability: str) -> list[tuple[RuntimeCommandAdapter, float, float]]:
            candidates = []
            for verdict in verdicts:
                if not (verdict.eligible or verdict.capacity_retry_at is not None or verdict.live_acceptance_blocked):
                    continue
                adapter = self.adapters[verdict.provider]
                retry_at = verdict.capacity_retry_at or 0.0
                expires_at = float("inf")
                if self.require_live_acceptance:
                    live = live_acceptance_status(
                        store, adapter.name, capability, ttl_seconds=self.live_acceptance_ttl_seconds, adapter=adapter,
                    )
                    if self.block_unproven and live["state"] == LIVE_PASSING:
                        expires_at = live["checked_at"] + live["ttl_seconds"]
                    elif live["state"] != LIVE_PASSING and (
                        self.block_unproven or not _optional_live_acceptance_reason(live["reason"])
                    ):
                        live_retry_at = live_acceptance_capacity_retry_at(store, adapter, capability)
                        if live_retry_at is None:
                            continue
                        retry_at = max(retry_at, live_retry_at)
                if retry_at <= expires_at:
                    candidates.append((adapter, retry_at, expires_at))
            return candidates

        implementers = ready_by(impl, "code")
        if not self.require_independent:
            return min((deadline for _, deadline, _ in implementers), default=0.0) or None
        reviewers = ready_by(review, "review")
        deadlines = (
            max(build_at, review_at)
            for builder, build_at, build_expires in implementers
            for reviewer, review_at, review_expires in reviewers
            if max(build_at, review_at) <= min(build_expires, review_expires) and _distinct(reviewer, builder)
        )
        return min(deadlines, default=0.0) or None

    def preflight_stage(
        self,
        store: Store,
        stage: str,
        task_id: str | None = None,
        *,
        implementer: str | None = None,
    ) -> tuple[bool, str, list[Verdict], list[Verdict]]:
        """Check only the provider pool needed by the task's current stage."""
        if stage in {IMPLEMENT, "PLAN"}:
            return self.preflight(
                store, task_id, implementation_only=task_id is not None and self.project is not None
                and approved_implementation_work(store, self.project, task_id),
            )
        impl = self.evaluate(store, IMPLEMENT, task_id)
        candidate = store.latest_candidate(task_id) if stage == REVIEW and task_id is not None else None
        review = self.evaluate(store, REVIEW, task_id, implementer if stage == REVIEW else None,
                               candidate_sha=str(candidate["sha"]) if candidate is not None else None)
        if stage == REVIEW:
            reviewers = [self.adapters[v.provider] for v in review if v.eligible]
            if self.require_independent and implementer:
                implementer_adapter = self.adapters.get(implementer)
                reviewers = [
                    adapter for adapter in reviewers
                    if not _same(adapter, implementer, implementer_adapter)
                    or (self._model_routing_enabled() and self.allow_same_provider_model_independence)
                ]
            if not reviewers:
                suffix = f" for implementer {implementer}" if implementer and self.require_independent else ""
                return False, f"no review provider is available{suffix}. REVIEW pool: {describe_verdicts(review)}", impl, review
        return True, "", impl, review

    def _has_independent_pair(
        self,
        store: Store,
        implementers: list[RuntimeCommandAdapter],
        reviewers: list[RuntimeCommandAdapter],
    ) -> bool:
        for i in implementers:
            for r in reviewers:
                if r.name.casefold() != i.name.casefold():
                    if _distinct(r, i):
                        return True
                    continue
                if self._model_routing_enabled():
                    if not self.allow_same_provider_model_independence:
                        continue
                    aliases = r.alias_map() if hasattr(r, "alias_map") else {}
                    i_models = self.eligible_model_adapters(store, IMPLEMENT, i)
                    r_models = self.eligible_model_adapters(store, REVIEW, r)
                    for im in i_models:
                        i_req = im.requested_model_for("code") if hasattr(im, "requested_model_for") else None
                        for rm in r_models:
                            r_req = rm.requested_model_for("review") if hasattr(rm, "requested_model_for") else None
                            if _distinct(rm, im):
                                distinct, _ = models_are_distinct(
                                    i_req, None, r_req, None, aliases=aliases, require_verified_effective=False,
                                )
                                if distinct:
                                    return True
                elif _distinct(r, i):
                    i_req = i.requested_model_for("code") if hasattr(i, "requested_model_for") else None
                    r_req = r.requested_model_for("review") if hasattr(r, "requested_model_for") else None
                    if i_req and r_req:
                        aliases = r.alias_map() if hasattr(r, "alias_map") else {}
                        distinct, _ = models_are_distinct(
                            i_req, None, r_req, None, aliases=aliases, require_verified_effective=False,
                        )
                        if not distinct:
                            continue
                    return True
        return False

    def review_adapter(
        self, store: Store, task_id: str, candidate_sha: str, implementer: str | None,
        *, excluded_providers: tuple[str, ...] = (), excluded_command_digests: tuple[str, ...] = (),
        preferred_providers: tuple[str, ...] = (),
        prior_role_providers: tuple[str, ...] = (),
        prior_role_identities: tuple[dict[str, object], ...] = (),
        project: Path | None = None,
    ) -> tuple[FallbackReviewAdapter | None, list[Verdict]]:
        verdicts = self.evaluate(store, REVIEW, task_id, implementer, project=project, candidate_sha=candidate_sha)
        blocked_commands = set(excluded_command_digests)
        if self.require_independent and implementer and not blocked_commands:
            frozen = implementation_identity(store, task_id, candidate_sha)
            if frozen is not None:
                blocked_commands.update(frozen["alias_digests"])
        if excluded_providers or blocked_commands:
            blocked_names = {name.casefold() for name in excluded_providers}
            def _provider_blocked(provider_name: str) -> bool:
                if provider_name.casefold() in blocked_names:
                    return True
                ad = self.adapters[provider_name]
                if self._model_routing_enabled() and (getattr(ad, "models", ()) or getattr(ad, "role_models", ())):
                    return False  # per-variant command blocking runs after model expansion below
                return any(command_digest(cmd) in blocked_commands for cmd in _commands(ad, "review"))

            verdicts = [Verdict(v.provider, False, "not_independent: command/provider belongs to another role")
                        if v.eligible and _provider_blocked(v.provider)
                        else v for v in verdicts]
        eligible = self.announce(store, REVIEW, task_id, verdicts, f" (candidate {candidate_sha[:10]}, implementer {implementer})")
        if not self.require_independent and implementer:
            # Independence is optional here, but a provider never reviews its own candidate: prefer others, else deterministic.
            implementer_adapter = self.adapters.get(implementer)
            eligible = [a for a in eligible if not _same(a, implementer, implementer_adapter)]
        if preferred_providers:
            preferred = {name.casefold(): index for index, name in enumerate(preferred_providers)}
            original = {adapter.name: index for index, adapter in enumerate(eligible)}
            eligible = sorted(
                eligible,
                key=lambda adapter: (
                    adapter.name.casefold() not in preferred,
                    preferred.get(adapter.name.casefold(), len(preferred)),
                    original[adapter.name],
                ),
            )
        if self._model_routing_enabled() and eligible:
            authority_project = project if project is not None else self.project
            excluded_impl_models: list[str] = []
            frozen_impl = implementation_identity(store, task_id, candidate_sha) if implementer else None
            if implementer:
                if frozen_impl is not None:
                    for key in ("requested_model", "verified_effective_model"):
                        val = frozen_impl.get(key)
                        if isinstance(val, str) and val:
                            excluded_impl_models.append(val)
                if frozen_impl is None:
                    impl_adapter = self.adapters.get(implementer)
                    if impl_adapter is not None and hasattr(impl_adapter, "requested_model_for"):
                        req = impl_adapter.requested_model_for("code")
                        if req:
                            excluded_impl_models.append(req)
            prior_providers_cf = {p.casefold() for p in prior_role_providers if p}
            prior_by_provider: dict[str, list[dict[str, object]]] = {}
            for item in prior_role_identities:
                if isinstance(item, dict) and isinstance(item.get("provider"), str) and item["provider"]:
                    key = item["provider"].casefold()
                    prior_providers_cf.add(key)
                    prior_by_provider.setdefault(key, []).append(item)
            priority_1: list[RuntimeCommandAdapter] = []
            priority_2: list[RuntimeCommandAdapter] = []
            for adapter in eligible:
                adapter_cf = adapter.name.casefold()
                is_same_impl = bool(implementer and adapter_cf == implementer.casefold())
                is_same_prior = adapter_cf in prior_providers_cf
                if (is_same_impl or is_same_prior) and self.require_independent:
                    if not self.allow_same_provider_model_independence:
                        continue
                    exclude_for_adapter = list(excluded_impl_models) if is_same_impl else []
                    for prior_item in prior_by_provider.get(adapter_cf, ()):
                        for key in ("requested_model", "verified_effective_model"):
                            val = prior_item.get(key)
                            if isinstance(val, str) and val:
                                exclude_for_adapter.append(val)
                    variants = self.eligible_model_adapters(
                        store,
                        REVIEW,
                        adapter,
                        exclude_models=tuple(exclude_for_adapter),
                    )
                    if is_same_impl and frozen_impl is not None:
                        variants = self._filter_variants_against_frozen_role(variants, frozen_impl, adapter.name)
                    if is_same_prior:
                        matching_priors = prior_by_provider.get(adapter_cf, ())
                        if not matching_priors:
                            variants = []
                        for prior_item in matching_priors:
                            variants = self._filter_variants_against_frozen_role(variants, prior_item, adapter.name)
                    if blocked_commands:
                        variants = [
                            v for v in variants
                            if not any(command_digest(cmd) in blocked_commands for cmd in _commands(v, "review"))
                        ]
                    if authority_project is not None:
                        variants = [
                            v for v in variants
                            if _governed_review_problem(
                                store, task_id, v, authority_project, candidate_sha, variants=[v],
                            ) is None
                        ]
                    priority_2.extend(variants)
                else:
                    variants = self.eligible_model_adapters(store, REVIEW, adapter)
                    if blocked_commands:
                        variants = [
                            v for v in variants
                            if not any(command_digest(cmd) in blocked_commands for cmd in _commands(v, "review"))
                        ]
                    if authority_project is not None:
                        variants = [
                            v for v in variants
                            if _governed_review_problem(
                                store, task_id, v, authority_project, candidate_sha, variants=[v],
                            ) is None
                        ]
                    priority_1.extend(variants)
            eligible = priority_1 + priority_2
        if not eligible:
            if self.require_independent:
                self.log(
                    "  REFUSED: independent review cannot be satisfied; providers considered: " + describe_verdicts(verdicts)
                )
            else:
                self.log("  no review provider eligible; using deterministic contract review")
            return None, verdicts
        return FallbackReviewAdapter(self, store, task_id, eligible), verdicts


def _commands(adapter: RuntimeCommandAdapter, capability: str) -> set[tuple[str, ...]]:
    identity_commands = getattr(adapter, "identity_commands", None)
    if identity_commands is not None:
        return set(identity_commands(capability))
    command_for = getattr(adapter, "command_for", None)
    return {command_for(capability) if command_for is not None else adapter.command}


def _distinct(reviewer: RuntimeCommandAdapter, implementer: RuntimeCommandAdapter) -> bool:
    """Independent means the review command/model identity does not alias an implementation command/model identity."""
    return not (_commands(reviewer, "review") & _commands(implementer, "code"))


def _same(adapter: RuntimeCommandAdapter, implementer: str, implementer_adapter: RuntimeCommandAdapter | None) -> bool:
    if implementer_adapter is None:
        return adapter.name.casefold() == implementer.casefold()
    return not _distinct(adapter, implementer_adapter)


class FallbackReviewAdapter:
    """Tries eligible reviewers in order; `name` always names the provider whose answer is returned."""

    records_provider_calls = True

    def __init__(self, pool: ProviderPool, store: Store, task_id: str, adapters: list[RuntimeCommandAdapter]):
        self.pool = pool
        self.store = store
        self.task_id = task_id
        self.adapters = adapters
        self.name = adapters[0].name
        self.attempts: list[dict[str, str]] = []
        self.outages: set[str] = set()  # providers that reported infrastructure trouble; not asked again by outer retries
        self.last_response: str | None = None

    def review_command_identity(self) -> dict | None:
        identity = getattr(self.adapters[0], "review_command_identity", None)
        return identity() if callable(identity) else None

    def reject_last_response(self, reason: str) -> None:
        """Make the next bounded retry use another provider after protocol-invalid output."""
        self.outages.add(self.name)
        self.attempts.append({"provider": self.name, "reason": reason})
        self.last_response = None

    def review_candidate(self, prompt: str, project: Path, candidate_sha: str) -> str:
        from .workload_preflight import require_frozen_workload_selection

        require_frozen_workload_selection(project, self.store, self.task_id)
        previous: str | None = None
        limiter = self.pool.limiter
        response = self.last_response or json.dumps({"decision": INFRASTRUCTURE_FAILURE, "reason": "no_review_provider_available"})
        for adapter in self.adapters:
            require_frozen_workload_selection(project, self.store, self.task_id)
            if adapter.name in self.outages:
                continue
            held: str | None = None
            if limiter is not None:
                held = limiter.acquire([adapter.name])  # waits for a free slot; None means the provider is cooling down
                if held is None:
                    reason = limiter.cooling(adapter.name) or "provider_cooldown"
                    self.pool.log(f"  skipped review provider {adapter.name}: {reason}")
                    self.attempts.append({"provider": adapter.name, "reason": reason})
                    previous = adapter.name
                    continue
            if previous is not None:
                self.pool.log(f"  fallback: {previous} failed ({self.attempts[-1]['reason']}) -> trying {adapter.name}")
            self.pool.log(
                f"  selected review provider {adapter.name} ({self.pool.kind(adapter.name)}): "
                f"{self.pool.why(REVIEW, adapter.name, previous is None)}"
            )
            self.name = adapter.name
            try:
                from .providers import _provider_budget_refusal

                budget_problem = _provider_budget_refusal(self.store, self.task_id, project)
                if budget_problem:
                    return json.dumps({"decision": INFRASTRUCTURE_FAILURE, "reason": "budget_exhausted", "provider_output": budget_problem})
                take_review_identity()  # a failed fallback cannot authenticate the next actor
                take_call_usage()
                started = time.monotonic()
                try:
                    if isinstance(adapter, RuntimeCommandAdapter):
                        try:
                            parameters = inspect.signature(adapter.review_candidate).parameters
                        except (TypeError, ValueError):
                            parameters = {}
                        if {"store", "task_id"} <= set(parameters):
                            response = adapter.review_candidate(
                                prompt,
                                project,
                                candidate_sha,
                                store=self.store,
                                task_id=self.task_id,
                            )
                        else:
                            # Preserve the public three-argument protocol for monkeypatched,
                            # subclassed, or older RuntimeCommandAdapter implementations.
                            response = adapter.review_candidate(prompt, project, candidate_sha)
                    else:  # test or externally supplied adapter retaining the public three-argument protocol
                        response = adapter.review_candidate(prompt, project, candidate_sha)
                except BaseException:
                    record_provider_call(self.store, task_id=self.task_id, purpose="review", provider=adapter.name,
                                         candidate_sha=candidate_sha, outcome="failed", reason="review_interrupted",
                                         duration_seconds=time.monotonic() - started, usage=take_call_usage())
                    raise
                reason = _infrastructure_reason(response)
                if reason is not None:
                    from .provider_review_operations import finish_review
                    finish_review(success=False, reason=reason)
                record_provider_call(self.store, task_id=self.task_id, purpose="review", provider=adapter.name,
                                     candidate_sha=candidate_sha, outcome="failed" if reason else "succeeded", reason=reason,
                                     duration_seconds=time.monotonic() - started, usage=take_call_usage())
            finally:
                if held is not None and limiter is not None:
                    limiter.release(held)
            if reason is None:
                self.pool.log(f"  final review provider: {adapter.name} ({self.pool.kind(adapter.name)})")
                self.pool.record_use(self.store, REVIEW, self.task_id, adapter.name, "ANSWERED")
                return response
            self.last_response = response
            req_model = adapter.requested_model_for("review") if hasattr(adapter, "requested_model_for") else None
            is_model_specific = reason == MODEL_UNAVAILABLE
            if _infrastructure_payload(response) is not None and not is_model_specific:
                self.outages.add(adapter.name)
            evidence = _infrastructure_evidence(response)
            upcoming = next((item.name for item in self.adapters if item.name not in {a["provider"] for a in self.attempts} and item.name != adapter.name), None)
            self.attempts.append({"provider": adapter.name, "reason": reason, **({"model": req_model} if req_model else {})})
            self.pool.record_failure(
                self.store,
                REVIEW,
                self.task_id,
                adapter.name,
                reason,
                model=req_model if is_model_specific else None,
                provider_output=evidence.get("provider_output"),
                retry_after=evidence.get("retry_after"),
                next_provider=upcoming,
            )
            if limiter is not None and not is_model_specific and _failure_cooldown_seconds(reason, self.pool.cooldown_seconds) > 0:
                limiter.cool_down(adapter.name, self.pool.cooldown_seconds, reason)
            previous = adapter.name
        self.pool.log("  all eligible review providers failed: " + "; ".join(f"{a['provider']}: {a['reason']}" for a in self.attempts))
        return response


def _infrastructure_payload(response: str) -> dict | None:
    parsed = parse_review_response(response)
    if isinstance(parsed, dict) and parsed.get("decision") == INFRASTRUCTURE_FAILURE:
        return parsed
    return None


def _infrastructure_reason(response: str) -> str | None:
    parsed = _infrastructure_payload(response)
    if parsed is not None:
        return str(parsed.get("reason") or "review_provider_failure")
    verdict = classify_review_response(response)  # an incomplete or findings-free "FAIL" answer is as unusable as garbage
    return verdict.reason if verdict.kind == VERDICT_REVIEW_INCOMPLETE else None


def _infrastructure_evidence(response: str) -> dict[str, str]:
    parsed = _infrastructure_payload(response) or {}
    evidence: dict[str, str] = {}
    for key in ("provider_output", "retry_after"):
        value = parsed.get(key)
        if isinstance(value, str) and value:
            evidence[key] = value
    if "provider_output" not in evidence and response:
        evidence["provider_output"] = sanitize_provider_output(response)
    return evidence


class PooledExecutor(Executor):
    """Implementation executor that walks the IMPLEMENT pool, falling back when a provider is unavailable."""

    name = "pool"

    def __init__(self, pool: ProviderPool):
        self.pool = pool

    def run(self, store: Store, task_id: str, claim_id: str | None, project: Path) -> ExecutionResult:
        from .workload_preflight import WorkloadPreflightError, require_frozen_workload_selection

        require_frozen_workload_selection(project, store, task_id)
        log = self.pool.log
        worktree = task_workspace(project, task_id)
        verdicts = self.pool.evaluate(store, IMPLEMENT, task_id, project=project)
        eligible = self.pool.announce(
            store, IMPLEMENT, task_id, verdicts, f"; isolated worktree {worktree} (project checkout is never edited)"
        )
        if not eligible:
            log("  REFUSED: no implementation provider available: " + describe_verdicts(verdicts))
            return ExecutionResult(
                ExecutionStatus.FAILED,
                capacity_failure=True,
                failure_reason="no_implementation_provider_available: " + describe_verdicts(verdicts),
            )
        failures: list[str] = []
        no_progress: list[str] = []
        incompatible: list[str] = []
        evidence_failures: list[str] = []
        policy_failures: list[str] = []
        reasons: list[str] = []
        walk: list[dict[str, str]] = []
        limiter = self.pool.limiter
        remaining = list(eligible)
        if self.pool.require_independent and self.pool._model_routing_enabled() and len(remaining) > 1:
            review_verdicts = self.pool.evaluate(store, REVIEW, task_id, project=project)
            eligible_reviewers = [self.pool.adapters[v.provider] for v in review_verdicts if v.eligible]
            cross = [
                a for a in remaining
                if any(r.name.casefold() != a.name.casefold() and _distinct(r, a) for r in eligible_reviewers)
            ]
            same_only = [
                a for a in remaining
                if a not in cross and self.pool._has_independent_pair(store, [a], eligible_reviewers)
            ]
            unpaired = [a for a in remaining if a not in cross and a not in same_only]
            remaining = cross + same_only + unpaired
        index = 0
        previous_name = ""
        while remaining:
            require_frozen_workload_selection(project, store, task_id)
            adapter = self.pool.reserve_next(store, IMPLEMENT, remaining)
            if adapter is None:
                break
            reserved = adapter.name
            held: str | None = None
            try:
                if limiter is not None and not limiter.has_room(adapter.name):
                    self.pool.release_reservation(IMPLEMENT, reserved)
                    reserved = ""
                    adapter = remaining[0]
                if limiter is not None:
                    # Wait for a free slot on any not-yet-tried provider, still honouring the policy order; a saturated
                    # preferred provider hands the task to the next one instead of being overloaded.
                    if not any(limiter.has_room(a.name) for a in remaining):
                        log(f"  every provider is at capacity; waiting for a slot ({', '.join(a.name for a in remaining)})")
                    candidates = [adapter.name] if reserved else [a.name for a in remaining]
                    held = limiter.acquire(candidates)
                    if held is None:
                        break  # every remaining provider went into cooldown while waiting
                    adapter = next(a for a in remaining if a.name == held)
                    if not reserved:
                        reserved_adapter = self.pool.reserve_next(store, IMPLEMENT, [adapter])
                        reserved = reserved_adapter.name if reserved_adapter is not None else ""
                    if adapter is not remaining[0]:
                        log(f"  provider {remaining[0].name} is at capacity -> using {adapter.name}")
                remaining.remove(adapter)
                if getattr(adapter, "models", ()) or getattr(adapter, "role_models", ()):
                    model_variants = self.pool.eligible_model_adapters(store, IMPLEMENT, adapter)
                    if not model_variants:
                        continue
                    if self.pool.require_independent and len(model_variants) > 1:
                        review_verdicts = self.pool.evaluate(store, REVIEW, task_id, project=project)
                        eligible_reviewers = [self.pool.adapters[v.provider] for v in review_verdicts if v.eligible]
                        paired = [
                            v for v in model_variants
                            if self.pool._has_independent_pair(store, [v], eligible_reviewers)
                        ]
                        adapter = paired[0] if paired else model_variants[0]
                    else:
                        adapter = model_variants[0]
                if index:
                    verb = "made no progress" if reasons[-1].startswith(NO_IMPLEMENTATION_CHANGE) else "failed"
                    log(f"  fallback: {previous_name} {verb} ({reasons[-1]}) -> trying {adapter.name}")
                log(
                    f"  selected implementation provider {adapter.name} ({self.pool.kind(adapter.name)}): "
                    f"{self.pool.why(IMPLEMENT, adapter.name, index == 0)}"
                )
                self.name = adapter.name
                try:
                    try:
                        require_frozen_workload_selection(project, store, task_id)
                        result = adapter.execute(store, task_id, claim_id, project)
                    except WorkloadPreflightError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - one provider crashing must not stop the fallback chain
                        reason = f"{type(exc).__name__}: {exc}"
                        result = ExecutionResult(
                            ExecutionStatus.FAILED,
                            capacity_failure=not _is_workspace_mutation_reason(reason),
                            failure_reason=reason,
                        )
                finally:
                    if held is not None and limiter is not None:
                        limiter.release(held)
            finally:
                if reserved:
                    self.pool.release_reservation(IMPLEMENT, reserved)
            previous_name = adapter.name
            index += 1
            if (result.failure_reason or "").startswith("candidate_environment_unavailable:"):
                store.add_audit_event(
                    "workspace.setup_failed",
                    {"task_id": task_id, "stage": IMPLEMENT,
                     "selected_provider": adapter.name, "provider_invoked": False,
                     "reason": result.failure_reason},
                )
                log(f"  environment setup failed; provider not invoked: {result.failure_reason}")
                return result
            if (result.failure_reason or "").startswith("capability_unavailable:"):
                reason = result.failure_reason or "capability_unavailable"
                reasons.append(reason)
                failures.append(f"{adapter.name}: {reason}")
                incompatible.append(adapter.name)
                walk.append(
                    {
                        "provider": adapter.name,
                        "outcome": reason,
                        "classification": "capability_compatibility",
                    }
                )
                store.add_audit_event(
                    "capability.provider_skipped",
                    {
                        "task_id": task_id,
                        "stage": IMPLEMENT,
                        "provider": adapter.name,
                        "provider_invoked": False,
                        "reason": reason,
                    },
                )
                log(
                    f"  provider {adapter.name} is incompatible with the requested capability; "
                    "trying the next provider"
                )
                continue
            if (result.failure_reason or "").startswith(CAPABILITY_EVIDENCE_MISSING + ":"):
                reason = result.failure_reason or CAPABILITY_EVIDENCE_MISSING
                reasons.append(reason)
                failures.append(f"{adapter.name}: {reason}")
                evidence_failures.append(adapter.name)
                walk.append(
                    {
                        "provider": adapter.name,
                        "outcome": reason,
                        "classification": "capability_evidence",
                    }
                )
                store.add_audit_event(
                    "capability.provider_evidence_failed",
                    {
                        "task_id": task_id,
                        "stage": IMPLEMENT,
                        "provider": adapter.name,
                        "reason": reason,
                    },
                )
                try:
                    _reset_worktree(store, project, task_id, claim_id)
                except WorkspaceMutation:
                    return ExecutionResult(
                        ExecutionStatus.FAILED,
                        failure_reason=EXTERNAL_WORKSPACE_MUTATION,
                    )
                log(
                    f"  provider {adapter.name} did not supply required skill-load evidence; "
                    "trying the next provider"
                )
                continue
            if (result.failure_reason or "").startswith(CAPABILITY_POLICY_VIOLATION + ":"):
                reason = result.failure_reason or CAPABILITY_POLICY_VIOLATION
                reasons.append(reason)
                failures.append(f"{adapter.name}: {reason}")
                policy_failures.append(adapter.name)
                walk.append(
                    {
                        "provider": adapter.name,
                        "outcome": reason,
                        "classification": "capability_policy",
                    }
                )
                try:
                    _reset_worktree(store, project, task_id, claim_id)
                except WorkspaceMutation:
                    return ExecutionResult(
                        ExecutionStatus.FAILED,
                        failure_reason=EXTERNAL_WORKSPACE_MUTATION,
                    )
                log(
                    f"  provider {adapter.name} violated capability policy; "
                    "trying the next provider"
                )
                continue
            if _is_workspace_mutation_reason(result.failure_reason):
                reason = EXTERNAL_WORKSPACE_MUTATION
                nxt = remaining[0].name if remaining else None
                reasons.append(reason)
                failures.append(f"{adapter.name}: {reason}")
                walk.append(
                    {
                        "provider": adapter.name,
                        "outcome": reason,
                        "classification": "workspace_integrity",
                    }
                )
                self.pool.record_workspace_integrity_failure(
                    store,
                    IMPLEMENT,
                    task_id,
                    adapter.name,
                    next_provider=nxt,
                )
                log(f"  quarantined {adapter.name}: task workspace changed outside StageMesh; trying a clean workspace")
                try:
                    _quarantine_mutated_worktree(store, project, task_id, adapter.name)
                except (GitError, OSError) as exc:
                    log(f"  REFUSED: could not quarantine mutated workspace after {adapter.name}: {type(exc).__name__}: {exc}")
                    return ExecutionResult(
                        ExecutionStatus.FAILED,
                        failure_reason=ALL_IMPLEMENTATION_PROVIDERS_EXHAUSTED + ": " + "; ".join(f"{item['provider']}: {item['outcome']}" for item in walk),
                        provider_attempts=walk,
                    )
                continue
            if result.capacity_failure or result.failure_reason == PROVIDER_TIMEOUT:
                reason = result.failure_reason or "provider_failure"
                req_model = adapter.requested_model_for("code") if hasattr(adapter, "requested_model_for") else None
                is_model_specific = reason == MODEL_UNAVAILABLE
                reasons.append(reason)
                failures.append(f"{adapter.name}: {reason}")
                classification = (
                    "model_unavailable" if is_model_specific
                    else "timeout" if result.failure_reason == PROVIDER_TIMEOUT
                    else "capacity"
                )
                walk.append({"provider": adapter.name, "outcome": reason, "classification": classification})
                nxt = remaining[0].name if remaining else None
                self.pool.record_failure(
                    store,
                    IMPLEMENT,
                    task_id,
                    adapter.name,
                    reason,
                    model=req_model if is_model_specific else None,
                    provider_output=result.provider_output,
                    retry_after=result.retry_after,
                    next_provider=nxt,
                )
                if is_model_specific:
                    next_variants = self.pool.eligible_model_adapters(store, IMPLEMENT, adapter)
                    if next_variants:
                        remaining.insert(0, next_variants[0])
                elif limiter is not None and result.capacity_failure:
                    limiter.cool_down(adapter.name, self.pool.cooldown_seconds, reason)
                try:
                    _reset_worktree(store, project, task_id, claim_id)
                except WorkspaceMutation:
                    return ExecutionResult(ExecutionStatus.FAILED, failure_reason=EXTERNAL_WORKSPACE_MUTATION)
                continue
            if result.failure_reason == NO_IMPLEMENTATION_CHANGE and result.status is ExecutionStatus.FAILED:
                proof = prove_task_already_satisfied(store, project, task_id)
                if proof is not None:
                    self.pool.record_use(store, IMPLEMENT, task_id, adapter.name, TASK_ALREADY_SATISFIED)
                    log(
                        f"  task already satisfied on {proof['baseline_sha'][:12]} by acceptance gates "
                        f"{', '.join(proof['acceptance_criteria'])}; provider {adapter.name} changed nothing"
                    )
                    return ExecutionResult(
                        ExecutionStatus.SUCCEEDED,
                        failure_reason=TASK_ALREADY_SATISFIED,
                        already_satisfied=True,
                        satisfaction={**proof, "provider": adapter.name, "task_id": task_id},
                    )
                nxt = remaining[0].name if remaining else None
                sequence = [item["provider"] for item in walk] + [adapter.name]
                self.pool.record_no_progress(
                    store,
                    IMPLEMENT,
                    task_id,
                    adapter.name,
                    next_provider=nxt,
                    sequence=sequence,
                    provider_output=result.provider_output,
                )
                reason = f"{NO_IMPLEMENTATION_CHANGE}; task unresolved"
                reasons.append(reason)
                no_progress.append(f"{adapter.name}: {NO_IMPLEMENTATION_CHANGE}")
                walk.append(
                    {
                        "provider": adapter.name,
                        "outcome": NO_IMPLEMENTATION_CHANGE,
                        "classification": "no_progress",
                        **(
                            {"provider_output": sanitize_provider_output(result.provider_output)}
                            if result.provider_output
                            else {}
                        ),
                    }
                )
                try:
                    _reset_worktree(store, project, task_id, claim_id)
                except WorkspaceMutation:
                    return ExecutionResult(ExecutionStatus.FAILED, failure_reason=EXTERNAL_WORKSPACE_MUTATION)
                continue
            self.pool.record_use(store, IMPLEMENT, task_id, adapter.name, str(result.status))
            log(f"  final implementation provider: {adapter.name} ({self.pool.kind(adapter.name)}); candidate {result.candidate_sha or '-'}; result {result.status}")
            return result
        ordered = [f"{item['provider']}: {item['outcome']}" for item in walk]
        if incompatible and len(incompatible) == len(walk):
            log("  REFUSED: no provider is compatible with the requested capabilities: " + "; ".join(ordered))
            return ExecutionResult(
                ExecutionStatus.FAILED,
                failure_reason=NO_COMPATIBLE_IMPLEMENTATION_PROVIDER + ": " + "; ".join(ordered),
                provider_attempts=walk,
            )
        if evidence_failures and len(evidence_failures) == len(walk):
            log("  REFUSED: no provider supplied required skill-load evidence: " + "; ".join(ordered))
            return ExecutionResult(
                ExecutionStatus.FAILED,
                failure_reason=NO_PROVIDER_WITH_SKILL_EVIDENCE + ": " + "; ".join(ordered),
                provider_attempts=walk,
            )
        capability_failures = len(incompatible) + len(evidence_failures) + len(policy_failures)
        if policy_failures and len(policy_failures) == len(walk):
            log("  REFUSED: every provider violated capability policy: " + "; ".join(ordered))
            return ExecutionResult(
                ExecutionStatus.FAILED,
                failure_reason=NO_PROVIDER_SATISFIED_CAPABILITY_POLICY + ": " + "; ".join(ordered),
                provider_attempts=walk,
            )
        if capability_failures == len(walk) and capability_failures:
            log("  REFUSED: no provider satisfied capability compatibility and evidence policy: " + "; ".join(ordered))
            return ExecutionResult(
                ExecutionStatus.FAILED,
                failure_reason=NO_PROVIDER_SATISFIED_CAPABILITY_POLICY + ": " + "; ".join(ordered),
                provider_attempts=walk,
            )
        if no_progress and not failures:
            log("  REFUSED: every eligible implementation provider made no progress: " + "; ".join(ordered))
            return ExecutionResult(
                ExecutionStatus.FAILED,
                failure_reason=ALL_IMPLEMENTATION_PROVIDERS_NO_PROGRESS + ": " + "; ".join(ordered),
                provider_attempts=walk,
            )
        if no_progress and failures:
            log("  REFUSED: every eligible implementation provider stopped without a candidate: " + "; ".join(ordered))
            return ExecutionResult(
                ExecutionStatus.FAILED,
                failure_reason=ALL_IMPLEMENTATION_PROVIDERS_EXHAUSTED + ": " + "; ".join(ordered),
                provider_attempts=walk,
            )
        log("  REFUSED: every eligible implementation provider failed: " + "; ".join(ordered))
        return ExecutionResult(
            ExecutionStatus.FAILED,
            capacity_failure=True,
            failure_reason=ALL_IMPLEMENTATION_PROVIDERS_FAILED + ": " + "; ".join(ordered),
            provider_attempts=walk,
        )


def _classification(outcome: str) -> str:
    if _is_workspace_mutation_reason(outcome):
        return "workspace_integrity"
    if outcome == PROVIDER_TIMEOUT:
        return "timeout"
    if outcome == NO_IMPLEMENTATION_CHANGE:
        return "no_progress"
    if outcome in _CAPACITY_OUTCOMES:
        return "capacity"
    return outcome or "unknown"


def pool_exhaustion_evidence(reason: str | None, attempts: list | None = None) -> dict[str, object]:
    """Structured audit for a pass that tried every eligible implementation provider and produced no candidate."""
    text = reason or ""
    prefix = next((item for item in POOL_EXHAUSTED_REASONS if text == item or text.startswith(item + ":")), None)
    if prefix is None and not attempts:
        return {}
    if attempts:
        outcomes = [
            {
                "provider": str(item.get("provider") or ""),
                "outcome": str(item.get("outcome") or ""),
                "classification": str(item.get("classification") or _classification(str(item.get("outcome") or ""))),
                **(
                    {"provider_output": sanitize_provider_output(item.get("provider_output"))}
                    if item.get("provider_output")
                    else {}
                ),
            }
            for item in attempts
        ]
    else:
        body = text[len(prefix) + 2 :] if prefix and text.startswith(prefix + ": ") else ""
        outcomes = []
        for part in [piece.strip() for piece in body.split(";") if piece.strip()]:
            provider, separator, outcome = part.partition(":")
            outcome = outcome.strip() if separator else part
            provider = provider.strip() if separator else ""
            outcomes.append(
                {"provider": provider, "outcome": outcome, "classification": _classification(outcome)}
            )
    return {
        "pool_exhausted": True,
        "candidate_produced": False,
        "provider_sequence": [item["provider"] for item in outcomes if item["provider"]],
        "provider_outcomes": outcomes,
        "no_further_provider": "every eligible configured implementation provider was exhausted",
    }


def prove_task_already_satisfied(store: Store, project: Path, task_id: str) -> dict[str, object] | None:
    """Proof that the frozen baseline already meets every acceptance criterion via its named required test.

    Fail closed when the contract has no executable criterion, a criterion is not exactly a required-test name,
    or any of those gates fails. Provider text, exit code, and an empty diff are not proof.
    """
    row = store.task_contract(task_id)
    if row is None:
        return None
    try:
        bound = bound_contract_from_record(dict(row))
    except (TypeError, ValueError):
        return None
    contract = bound.contract
    criteria = contract.acceptance_criteria
    baseline = bound.baseline_sha
    if not contract.explicit or not criteria or not baseline or len(set(criteria)) != len(criteria):
        return None
    by_name = {gate.name: gate for gate in contract.required_tests}
    gates = []
    for criterion in criteria:
        gate = by_name.get(criterion)
        if gate is None:
            return None
        gates.append(gate)
    try:
        with candidate_workspace(project, baseline) as checkout:
            results = [run_gate(checkout, gate) for gate in gates]
    except (GitError, OSError):
        return None
    if not results or any(result.status != "PASSED" for result in results):
        return None
    return {
        "baseline_sha": baseline,
        "contract_hash": bound.digest,
        "acceptance_criteria": list(criteria),
        "gates": [{"name": result.name, "status": result.status, "returncode": result.returncode} for result in results],
    }


def _reset_worktree(store: Store, project: Path, task_id: str, claim_id: str | None) -> None:
    """Discard a failed provider's partial edits so the next provider starts from the last commit, and seal that as the workspace state."""
    with owned_workspace(store, project, task_id, ExecutionKind.IMPLEMENTATION, claim_id=claim_id) as lease:
        result = execute_preserved_cleanup(
            store,
            project,
            task_id,
            lease.path,
            "HEAD",
            "discard a failed provider's partial edits only after preserving them",
        )
        if not result.completed:
            raise GitError("failed provider worktree cleanup did not complete")
        lease.seal()


def _quarantine_mutated_worktree(store: Store, project: Path, task_id: str, provider: str) -> None:
    """Replace a provider-mutated task worktree so the next provider starts from trusted state."""
    old = task_workspace(project, task_id)
    baseline = store.task_baseline(task_id)
    quarantine_ref: str | None = None
    if (old / ".git").exists():
        snapshot = GitFacts(old).snapshot_worktree(
            old,
            f"StageMesh quarantine of {task_id}: provider {provider} rewrote the task worktree",
        )
        if snapshot:
            quarantine_ref = f"refs/stagemesh/quarantine/{_task_key(task_id)}/{snapshot[:12]}"
            GitFacts(project).ensure_ref(quarantine_ref, snapshot)
    remove_task_workspace(project, task_id)
    clean = prepare_task_workspace(project, task_id)
    if baseline and not execute_preserved_cleanup(
        store,
        project,
        task_id,
        clean,
        baseline,
        "place a replacement worktree on the trusted task baseline",
    ).completed:
        raise GitError("replacement provider worktree could not be placed on the trusted baseline")
    record_audit(
        store,
        "provider.workspace_quarantined",
        {
            "task_id": task_id,
            "provider": provider,
            "reason": EXTERNAL_WORKSPACE_MUTATION,
            "classification": "workspace_integrity",
            "candidate_produced": False,
            "old_workspace": str(old),
            "replacement_workspace": str(clean),
            "baseline_sha": baseline or "",
            "quarantine_ref": quarantine_ref,
        },
    )
