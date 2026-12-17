from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

from . import __version__
from .acceptance import AcceptanceValidationError, local_acceptance_report
from .acceptance_matrix import AcceptanceMatrixValidationError, acceptance_matrix
from .activity import ActivityEntry, ActivityPage, ActivityQuery, ActivityQueryError, query_activity
from .agent_skills import SkillPackError, builtin_skill_inventory, skill_selection_preview
from .audit import AuditValidationError, export_audit_jsonl, record_audit
from .autonomy.cli import register_autonomy_commands
from .autonomy.github_adapter import GitHubHostedCI
from .autonomy.integration import SupervisedIntegrator
from .autonomy.isolation import check_isolation
from .autonomy.review_adapter import supervise_reviewer
from .autonomy.supervisor import Supervisor
from .autonomy.wiring import SUPERVISED_MIN_REFRESH_ATTEMPTS, load_settings
from .blocked_recovery import can_auto_retry
from .browser_evidence import (
    BrowserEvidenceError,
    browser_evidence_accepted,
    browser_evidence_context,
    browser_evidence_required,
    browser_review_requirement,
    capture_browser_evidence,
    decide_browser_evidence,
    parse_capture_request,
    parse_server_command,
)
from .capabilities import (
    ATTACHMENT_REQUIRED,
    OBSERVED_LOAD_REQUIRED,
    CapabilityRegistryError,
    plan_capability_enabled,
    plan_capability_pin,
    plan_capability_registration,
    plan_skill_evidence_mode,
    register_capability,
    set_capability_enabled,
    set_capability_pin,
    set_skill_evidence_mode,
    skill_evidence_mode,
    task_capability_report,
)
from .capabilities import REGISTRY_PATH as CAPABILITY_REGISTRY_PATH
from .capabilities import inventory as capability_inventory
from .capability_contracts import (
    plan_task_capabilities,
    set_task_capabilities,
    task_capability_preflight,
)
from .capability_discovery import discover_capabilities, plan_discovered_registration
from .capability_vendor import plan_capability_vendor, vendor_capability
from .capacity import CapacityKind, CapacityRegistry, CapacityValidationError
from .ci import CIValidationError, broken_future_feature_gate, default_gates
from .ci_optimization import CIOptimizationError, recommend_batch_size
from .ci_wait import decide_ci_wait
from .completion_audit import CompletionAuditValidationError, completion_audit
from .concurrency import IntegrationLock, ProviderLimiter
from .config import (
    GOVERNANCE_PROFILES,
    ConfigValidationError,
    StageMeshConfig,
    TaskSelectionConfig,
    load_config,
)
from .config_edit import edit_config
from .config_migration import (
    config_path_for,
    plan_provider_stage_command_migration,
    write_provider_stage_command_migration,
)
from .contract_check import check_contract, format_report
from .coordinator import Coordinator, TargetSelection, TargetSelectionError
from .dashboard import dashboard_summary, render_dashboard
from .demo import DemoValidationError, create_demo_project
from .diagnosis import DiagnosisPolicy, diagnose, format_findings, make_adapter_analyst
from .distributed import WorkQueue, WorkQueueError
from .domain import Stage, TaskStatus
from .e2e_acceptance import EndToEndAcceptanceValidationError, project_development_journey
from .efficiency import BudgetPolicy
from .external_evidence import (
    ExternalEvidenceValidationError,
    external_evidence_records,
    record_external_evidence,
)
from .final_report import FinalReportValidationError, candidate_sha, render_final_report
from .git import GitError, GitWorkspace
from .git_identity import identity_report
from .github import GitHubClient, UrlLibGitHubTransport, detect_github_repository, github_cli_token
from .github_acceptance import run_github_acceptance
from .github_bootstrap import GitHubBootstrapResult, classify_unlabeled_github_issues
from .handoff import HandoffError, build_handoff, write_handoff
from .objectives import ObjectivePlanner, ObjectiveValidationError
from .observability import health
from .operator import operator_report
from .operator_actions import (
    OperatorActionError,
    adopt_candidate,
    recover_implementation_identity,
    recover_stale,
    release_unknown_execution,
    task_details,
)
from .parallel import (
    ParallelRunner,
    ParallelSummary,
    SetupRefused,
    request_queue_control,
    worker_id_for,
)
from .persistence import Store, StoreValidationError
from .persistence_backends import probe_backend
from .postgres_store import PostgresStore, PostgresUnavailable, postgres_schema_contract
from .process_identity import current_process_identity
from .profile import ProfileError, load_profile
from .profile_default import ensure_profile, is_placeholder, suggested_test_command
from .provider_acceptance import (
    _latest_live_acceptance_payload,
    live_acceptance_status,
    live_provider_readiness,
    record_live_provider_acceptance,
    run_live_provider_smoke,
    run_provider_acceptance,
)
from .provider_catalog import (
    PROVIDER_CATALOG,
    balanced_provider_pools,
    discovered_provider_entries,
    migrate_unsafe_bundled_provider_commands,
)
from .provider_cooldown import active_cooldowns, clear_cooldown, format_cooldowns
from .provider_pause import (
    format_operator_pauses,
    is_provider_paused,
    operator_pause_rows,
    set_provider_paused,
)
from .provider_pool import (
    IMPLEMENT,
    REVIEW,
    STAGE_CAPABILITY,
    PooledExecutor,
    ProviderLog,
    ProviderPool,
    configured_stage_pools,
    describe_verdicts,
)
from .providers import ProviderValidationError, adapters_from_config, stage_command_summary
from .queue_reconcile import ReconcileOptions, reconcile_queue
from .queue_run import QueueRunner
from .queue_visibility import format_queue_control, queue_control_report
from .recovery import (
    RecoveryRefusal,
    advance_baseline,
    format_doctor,
    rebaseline_task,
    rebind_contract,
    resume_task,
    task_doctor,
)
from .redaction import redact_command_secrets, redact_mapping, redact_url_credentials
from .registry import (
    GlobalRegistry,
    ProjectRegistration,
    RegistryConflictError,
    RegistryValidationError,
)
from .release import ReleaseValidationError, build_release_artifact
from .release_readiness import ReleaseReadinessValidationError, release_readiness
from .remote_hosting import RemoteHostingPlanError, validate_remote_hosting_plan
from .retry import RetryRegistry, RetryValidationError
from .review import Reviewer
from .routing import RoutingMode
from .run_ready import RunSummary, format_excerpt, format_step_update, format_stop, run_ready
from .runtime_info import format_runtime, runtime_info
from .security import SecurityBoundaryError, WorkspaceBoundary
from .serialized_integration import SerializedIntegrator
from .spec_integrity import resolve_pinned_adapter, run_openspec_validation, spec_audit_report
from .spec_planning import (
    PlanningApprovalRefusal,
    PlanningChallengeRefreshRefusal,
    record_planning_approval,
    retire_planning_challenge,
)
from .spec_refs import SpecAdapterError
from .stage_dispatch import stage_dispatch_refusal
from .task_sources import (
    GitHubOutboundSync,
    LocalBacklogSource,
    SourceRefreshBusy,
    TaskSourceValidationError,
    refresh_unscoped_sources,
    sync_source,
    task_sources_from_config,
)
from .timing import format_task_timing, task_timing
from .validation_plan import derive_validation_plan
from .work_transport import (
    WorkTransportError,
    import_ack,
    write_ack_envelope,
    write_packet_envelope,
)
from .workers import WorkerValidationError, heartbeat_worker, register_worker
from .workload_preflight import preflight_workload
from .workspaces import legacy_worktree_roots, sweep_task_worktrees, worktree_root

DEFAULT_GITHUB_SOURCE_LABELS = ("stagemesh:ready",)
DEFAULT_GITHUB_EXCLUDED_LABELS = (
    "stagemesh:blocked",
    "stagemesh:deferred",
    "status:BLOCKED",
    "status:REMEDIATING",
)


def runtime_dir(project: Path) -> Path:
    return project / ".stagemesh"


def db_path(project: Path) -> Path:
    return runtime_dir(project) / "stagemesh.sqlite3"


def _ensure_default_github_task_source(project: Path) -> bool:
    with edit_config(runtime_dir(project) / "config.json") as edit:
        data = edit.data
        load_config(project)  # Validate existing settings before any migration write.
        detected = detect_github_repository(project)
        github = data.setdefault("github", {})
        if not isinstance(github, dict):
            raise ConfigValidationError("github must be an object")
        for key in ("owner", "repo"):
            if key in github and (not isinstance(github[key], str) or not github[key].strip()):
                raise ConfigValidationError(f"github.{key} must be a non-empty string")
        changed = False
        if detected is not None:
            if "owner" not in github:
                github["owner"] = detected.owner
                changed = True
            if "repo" not in github:
                github["repo"] = detected.repo
                changed = True
        if github.get("owner") and github.get("repo"):
            if "auto_label_unlabeled" not in github:
                github["auto_label_unlabeled"] = False
                changed = True
            if "task_sources" not in data:
                data["task_sources"] = [{
                    "name": "github", "type": "github",
                    "labels": list(DEFAULT_GITHUB_SOURCE_LABELS),
                    "excluded_labels": list(DEFAULT_GITHUB_EXCLUDED_LABELS),
                }]
                changed = True
        if changed:
            edit.write()
        return changed


def _ensure_provider_registry(
    project: Path,
) -> tuple[bool, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Merge newly installed provider plugins into the project registry without provider calls."""
    with edit_config(runtime_dir(project) / "config.json") as edit:
        data = edit.data
        providers = data.get("providers", {})
        if not isinstance(providers, dict):
            raise ConfigValidationError("providers must be an object")
        hardened = set(migrate_unsafe_bundled_provider_commands(providers))
        available = discovered_provider_entries()
        changed = bool(hardened)
        for name, entry in available.items():
            if name not in providers:
                providers[name] = entry
                changed = True
        if _ensure_project_agy_settings(project, providers):
            hardened.add("agy")
            changed = True
        if "providers" not in data:
            data["providers"] = providers
            changed = True
        if changed:
            edit.write()
        return (
            changed,
            tuple(sorted(str(name) for name in providers)),
            tuple(sorted(available)),
            tuple(sorted(hardened)),
        )


def _ensure_project_agy_settings(project: Path, providers: dict[str, object]) -> bool:
    """Make StageMesh's bundled AGY adapter safely usable without manual setup.

    Customized provider commands remain operator-owned.  Only the exact bundled
    command receives a project-local settings file, and an existing settings
    file is never overwritten.
    """
    entry = providers.get("agy")
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    bundled = next(item.command for item in PROVIDER_CATALOG if item.name == "agy")
    if not isinstance(command, str):
        return False
    settings_path = (runtime_dir(project) / "agy-settings.json").resolve()
    managed_command = f"{bundled} --settings {shlex.quote(str(settings_path))}"
    if command != bundled and not _is_managed_agy_command(command, settings_path, bundled):
        return False
    changed = command != managed_command
    settings = _generated_agy_settings()
    if not settings_path.exists():
        _write_generated_agy_settings(settings_path, settings, replace=False)
        changed = True
    else:
        try:
            existing_settings = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            existing_settings = None
        legacy_settings = _legacy_0617_generated_agy_settings()
        if existing_settings == legacy_settings:
            _write_generated_agy_settings(settings_path, settings, replace=True)
            changed = True
    entry["command"] = managed_command
    return changed


def _generated_agy_settings() -> dict[str, object]:
    """Return only settings accepted by the bundled headless AGY CLI."""
    return {
        "toolPermission": "proceed-in-sandbox",
        "enableTerminalSandbox": True,
        "allowNonWorkspaceAccess": False,
        "permissions": {
            "allow": [],
            "deny": [
                "write_file(.git/)",
                "write_file(.stagemesh/)",
                "command(git commit)",
                "command(git push)",
                "command(git reset)",
                "command(git clean)",
                "command(git checkout)",
                "command(git switch)",
                "command(git merge)",
                "command(git rebase)",
                "command(git cherry-pick)",
                "command(git branch)",
                "command(git tag)",
                "read_url(*)",
                "execute_url(*)",
                "mcp(*)",
            ],
            "ask": [],
        },
    }


def _legacy_0617_generated_agy_settings() -> dict[str, object]:
    settings = _generated_agy_settings()
    return {
        "$schema": "https://antigravity.google/schemas/v1/settings.json",
        **settings,
    }


def _write_generated_agy_settings(
    settings_path: Path, settings: dict[str, object], *, replace: bool
) -> None:
    temporary = settings_path.with_name(f".{settings_path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        if replace or not settings_path.exists():
            os.replace(temporary, settings_path)
    finally:
        temporary.unlink(missing_ok=True)


def _is_managed_agy_command(command: str, settings_path: Path, bundled: str) -> bool:
    """Recognize only StageMesh's own project settings suffix for repair/migration."""
    try:
        args = shlex.split(command)
        bundled_args = shlex.split(bundled)
    except ValueError:
        return False
    if not args or Path(args[0]).stem.casefold() != "agy":
        return False
    values: list[str] = []
    command_args: list[str] = []
    skip_next = False
    for index, argument in enumerate(args[1:], start=1):
        if skip_next:
            skip_next = False
            continue
        if argument == "--settings" and index + 1 < len(args):
            values.append(args[index + 1])
            skip_next = True
        elif argument.startswith("--settings="):
            values.append(argument.split("=", 1)[1])
        else:
            command_args.append(argument)
    if len(values) != 1:
        return False
    if [args[0], *command_args] != bundled_args:
        return False
    configured = Path(values[0]).expanduser()
    return configured == settings_path or (
        configured.name == settings_path.name
        and configured.parent.name == settings_path.parent.name
        and settings_path.parent.name == ".stagemesh"
    )


def _split_setup_command(raw: str) -> tuple[str, ...]:
    """Split a user-confirmed command without treating shell operators as executable syntax."""
    try:
        parts = shlex.split(raw, posix=False)
    except ValueError as exc:
        raise ConfigValidationError(f"--test-command is not valid: {exc}") from exc
    cleaned = tuple(
        part[1:-1] if len(part) >= 2 and part[0] == part[-1] and part[0] in {"'", '"'} else part
        for part in parts
    )
    if not cleaned or any(not part for part in cleaned):
        raise ConfigValidationError("--test-command must contain an executable command")
    return cleaned


def _format_setup_command(command: tuple[str, ...]) -> str:
    return subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)


def _write_provider_authorization(project: Path, requested: tuple[str, ...]) -> tuple[str, ...]:
    """Add explicitly selected providers to the project allowlist without changing its registry or routing policy."""
    with edit_config(runtime_dir(project) / "config.json") as edit:
        data = edit.data
        providers = data.get("providers")
        if not isinstance(providers, dict):
            raise ConfigValidationError("provider registry must be initialized before authorization")
        known = tuple(str(name) for name in providers)
        unknown = sorted(set(requested) - set(known))
        if unknown:
            raise ConfigValidationError(
                f"cannot authorize provider(s) not detected in this project: {', '.join(unknown)}; detected: {', '.join(known) or 'none'}"
            )
        section = data.get("authorization", {})
        if not isinstance(section, dict):
            raise ConfigValidationError("authorization must be an object")
        existing = section.get("unattended_providers", [])
        if existing and (not isinstance(existing, list) or not all(isinstance(name, str) for name in existing)):
            raise ConfigValidationError("authorization.unattended_providers must be a list of provider names")
        names = tuple(dict.fromkeys([*(str(name) for name in existing), *requested]))
        if names:
            section["unattended_providers"] = list(names)
            data["authorization"] = section
            edit.write()
        return names


def _available_planning_providers(config: StageMeshConfig, candidates: tuple[str, ...]) -> tuple[str, ...]:
    adapters = {adapter.name: adapter for adapter in adapters_from_config(config, unattended=True)}
    return tuple(
        name for name in candidates if name in adapters and "review" in adapters[name].capabilities
        and not adapters[name].denied and adapters[name].check_stage_capacity("review") == "AVAILABLE"
    )


def _configure_governance_profile(
    project: Path,
    profile: str | None,
    *,
    planner_provider: str | None,
    challenger_provider: str | None,
    authority_id: str | None,
    approver_id: str | None,
    available_providers: tuple[str, ...],
) -> bool:
    """Atomically opt a project into a fail-closed governance profile.

    Provider roles may be selected deterministically from already-authorized,
    currently installed adapters. Accountable authority is never inferred.
    """
    supplied = any((planner_provider, challenger_provider, authority_id, approver_id))
    if profile is None:
        if supplied:
            raise ConfigValidationError(
                "governance role and authority options require --governance-profile"
            )
        return False
    if profile not in GOVERNANCE_PROFILES:
        raise ConfigValidationError(
            f"governance profile must be one of: {', '.join(GOVERNANCE_PROFILES)}"
        )
    with edit_config(runtime_dir(project) / "config.json") as edit:
        data = edit.data
        current = load_config(project)
        authorized = set(current.authorized_providers or ())
        candidates = tuple(name for name in available_providers if name in authorized)
        eligible = _available_planning_providers(current, candidates)
        gate = data.get("planning_gate", {})
        if not isinstance(gate, dict):
            raise ConfigValidationError("planning_gate must be an object")
        selected_planner = planner_provider or _string_option(gate.get("planner_provider"))
        selected_challenger = challenger_provider or _string_option(gate.get("challenger_provider"))
        if selected_planner is None:
            selected_planner = eligible[0] if eligible else None
        if selected_challenger is None:
            selected_challenger = next((name for name in eligible if name != selected_planner), None)
        if not selected_planner or not selected_challenger or selected_planner == selected_challenger:
            raise ConfigValidationError(
                "governed-sdd setup needs two distinct installed and authorized REVIEW-capable providers; "
                "authorize them during init or pass --planner-provider and --challenger-provider"
            )
        unavailable = [
            name
            for name in (selected_planner, selected_challenger)
            if name not in candidates
        ]
        if unavailable:
            raise ConfigValidationError(
                "governance provider roles must use installed and authorized providers: "
                f"{', '.join(unavailable)}"
            )
        missing_review = [name for name in (selected_planner, selected_challenger) if name not in eligible]
        if missing_review:
            raise ConfigValidationError(f"governance provider roles require an available REVIEW command: {', '.join(missing_review)}")
        from .planning_execution import planning_role_error

        planned = replace(current, planner_provider=selected_planner, challenger_provider=selected_challenger)
        error = planning_role_error(planned, adapters_from_config(current, unattended=True))
        if error is not None:
            raise ConfigValidationError(str(error))
        authority = gate.get("approval_authority", {})
        if authority and not isinstance(authority, dict):
            raise ConfigValidationError("planning_gate.approval_authority must be an object")
        existing_authority = authority if isinstance(authority, dict) else {}
        selected_authority = authority_id or _string_option(existing_authority.get("authority_id"))
        selected_approver = approver_id or _string_option(existing_authority.get("approver_id"))
        if not selected_authority or not selected_approver:
            raise ConfigValidationError(
                "governed-sdd setup requires an accountable identity; pass both "
                "--approval-authority-id and --approver-id (for example, a project-owner authority and GitHub login)"
            )
        routing = data.get("routing", {})
        merging = data.get("merging", {})
        if not isinstance(routing, dict):
            raise ConfigValidationError("routing must be an object")
        if not isinstance(merging, dict):
            raise ConfigValidationError("merging must be an object")
        data["governance_profile"] = profile
        routing["require_independent_review"] = True
        data["routing"] = routing
        merging["mode"] = "pr_only"
        data["merging"] = merging
        gate.update(
            {
                "require_approved_spec": True,
                "require_plan_challenge": True,
                "planner_provider": selected_planner,
                "challenger_provider": selected_challenger,
                "approval_authority": {
                    "version": 1,
                    "authority_id": selected_authority,
                    "approver_id": selected_approver,
                },
            }
        )
        data["planning_gate"] = gate
        changed, _ = edit.write(validate=lambda candidate: load_config(project, config_path=candidate))
        return changed


def _string_option(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _interactive_init(args: argparse.Namespace) -> bool:
    return not args.json and bool(sys.stdin) and sys.stdin.isatty()


def _prompt_provider_authorization(project: Path, available: tuple[str, ...]) -> tuple[str, ...]:
    """Collect one explicit opt-in for newly available provider plugins; never invokes a provider."""
    authorized = tuple(load_config(project).authorized_providers or ())
    candidates = tuple(name for name in available if name not in authorized)
    if not candidates:
        return authorized
    print("\nCoding-agent authorization")
    print("StageMesh found installed provider plugins that are not active for unattended work.")
    if authorized:
        print(f"Already active: {', '.join(authorized)}")
    print("StageMesh needs permission to start selected coding agents without asking again for every task.")
    print("This permits project edits through the configured agent commands; StageMesh still enforces project scope and review policy.")
    for number, name in enumerate(candidates, start=1):
        print(f"  {number}. {name} (installed adapter plugin)")
    print("Independent review needs distinct implementation and review command identities.")
    try:
        answer = input(
            f"Activate all installed provider plugins ({', '.join(candidates)})? "
            "[y/N, or enter names/numbers separated by commas]: "
        ).strip()
    except EOFError:
        return ()
    if not answer:
        return authorized
    if answer.casefold() in {"y", "yes"}:
        return _write_provider_authorization(project, candidates)
    selected: list[str] = []
    for token in (part.strip() for part in answer.split(",")):
        name = candidates[int(token) - 1] if token.isdigit() and 1 <= int(token) <= len(candidates) else token
        if name not in candidates:
            print(f"authorization not saved: {token!r} is not one of the newly available agents")
            return authorized
        selected.append(name)
    return _write_provider_authorization(project, tuple(selected))


def _prompt_test_command(project: Path) -> tuple[str, ...] | None:
    suggestion = suggested_test_command(project)
    print("\nProject validation")
    if suggestion is not None:
        shown = _format_setup_command(suggestion)
        print(f"StageMesh found test files but no test configuration. Suggested command: {shown}")
        print("StageMesh will record this command but will not run it during setup. Confirm only if it is the project's normal safe test command.")
        try:
            answer = input("Use this validation command? [y/N]: ").strip().casefold()
        except EOFError:
            return None
        if answer in {"y", "yes"}:
            return suggestion
    else:
        print("StageMesh could not safely detect a project test command.")
        print("Choose one:")
        print("  1. Let StageMesh add basic Python unittest validation with the first task")
        print("  2. Enter this project's existing test command")
        print("  3. Leave setup incomplete for now")
    try:
        custom = input("Selection, or enter the existing test command directly [3]: ").strip()
    except EOFError:
        return None
    if custom == "1":
        return ("stagemesh", "validation-bootstrap")
    if custom in {"", "3"}:
        return None
    if custom == "2":
        try:
            custom = input("Existing test command: ").strip()
        except EOFError:
            return None
    return _split_setup_command(custom) if custom else None


def _missing_github_task_source_check(config, project: Path) -> dict[str, object] | None:
    if not (config.github.owner and config.github.repo):
        return None
    if any(source.kind == "github" for source in config.task_sources):
        return None
    config_path = runtime_dir(project) / "config.json"
    if config_path.exists() and "task_sources" in json.loads(config_path.read_text(encoding="utf-8")):
        return None  # Local-only and disabled-source projects remain supported.
    return {
        "name": "task_sources",
        "ok": False,
        "detail": f"GitHub repository {config.github.owner}/{config.github.repo} has no GitHub task source configured",
        "fatal": True,
        "fix": "stagemesh init",
    }


def _init_readiness(
    project: Path,
    config: StageMeshConfig,
    profile_status: str,
    profile_detail: str,
    registered_providers: tuple[str, ...],
    source_sync: dict[str, str],
    github_classification: GitHubBootstrapResult,
) -> dict[str, object]:
    """Report every init-time condition that would predictably block later work."""
    checks: list[dict[str, str]] = []

    def add(name: str, ok: bool, detail: str, fix: str = "") -> None:
        checks.append(
            {
                "name": name,
                "status": "ready" if ok else "blocked",
                "detail": detail,
                **({"fix": fix} if not ok and fix else {}),
            }
        )

    profile = None
    if profile_status != "invalid":
        try:
            profile = load_profile(project)
        except (OSError, ProfileError):  # The detailed parser error is already captured by ensure_profile.
            profile = None
    add(
        "project_profile",
        profile is not None,
        f"usable profile at {profile_detail}" if profile is not None else profile_detail,
        "repair or remove .stagemesh/profile.json, then rerun `stagemesh init`",
    )
    real_gates = profile is not None and not is_placeholder(profile)
    gate_detail = (
        f"{len(profile.gates)} project validation gate(s) configured"
        if profile is not None and real_gates
        else "no project test configuration was detected; `git diff --check` alone cannot validate development work"
    )
    suggested = suggested_test_command(project)
    gate_fix = (
        f"confirm the detected test command with `stagemesh init --test-command \"{_format_setup_command(suggested)}\"`, "
        "or rerun `stagemesh init` in a terminal and accept the setup prompt"
        if suggested
        else "rerun `stagemesh init --test-command \"<the command your team normally uses to test this project>\"`; "
        "StageMesh will create the profile safely"
    )
    add(
        "validation_gates",
        real_gates,
        gate_detail,
        gate_fix,
    )
    add(
        "provider_registry",
        bool(registered_providers),
        (
            f"registered providers: {', '.join(registered_providers)}"
            if registered_providers
            else "no supported or project-defined provider is registered"
        ),
        "install or configure at least one provider, remove the empty providers snapshot if present, then rerun `stagemesh init`",
    )
    from .baseline import resolve_integration_ref
    from .planning_execution import governed_planning_error, planning_role_error
    from .run_window import INTEGRATION_PR, _window_provider_pool, repository_preflight_checks

    store = Store(db_path(project))
    try:
        pool = _window_provider_pool(config, strict_live=False)
        provider_routing_ready, provider_error, implementation, review = pool.preflight(store)
    finally:
        store.close()
    available_implementation = [verdict.provider for verdict in implementation if verdict.eligible]
    available_review = [verdict.provider for verdict in review if verdict.eligible]
    add(
        "provider_authorization",
        provider_routing_ready,
        (
            f"available implementation providers: {', '.join(available_implementation)}; "
            f"available review providers: {', '.join(available_review) or 'not required'}"
            if provider_routing_ready
            else provider_error
        ),
        (
            "rerun `stagemesh init` in a terminal to choose from detected agents "
            f"({', '.join(registered_providers)}), or pass `--authorize-provider NAME` once per agent; "
            "configure distinct implementation and review commands if independent review is required"
            if registered_providers
            else "install at least one coding-agent CLI, then rerun `stagemesh init`"
        ),
    )
    if config.planner_provider or config.challenger_provider:
        if config.governance_profile == "governed-sdd":
            planning_store = Store(db_path(project))
            try:
                planning_error = governed_planning_error(planning_store, config)
            finally:
                planning_store.close()
        else:
            planning_error = planning_role_error(config, adapters_from_config(config, unattended=True))
        add(
            "planning_roles", planning_error is None,
            str(planning_error) if planning_error else "independent planning REVIEW commands are available",
            "configure distinct authorized REVIEW commands in .stagemesh/config.json and rerun stagemesh init",
        )
    from .survivor_wave import git_repo_state

    base_ref = resolve_integration_ref(project, config.integration_ref) or "HEAD"
    repository_state = None
    if base_ref.startswith("refs/heads/"):
        repository_store = Store(db_path(project))
        try:
            repository_state = git_repo_state(repository_store, project, base_ref)()
        except Exception:  # noqa: BLE001 - the shared repository check reports the actionable refusal.
            repository_state = None
        finally:
            repository_store.close()
    for check in repository_preflight_checks(
        integration_mode=INTEGRATION_PR,
        base_ref=base_ref,
        state=repository_state,
        current_ref=_current_branch_ref(project),
        check_checkout=True,
    ):
        add(check.name, check.ok, check.detail, check.fix)
    synced = source_sync.get("status") == "synced"
    add(
        "task_source_sync",
        synced,
        "task sources synchronized" if synced else f"task-source sync was deferred ({source_sync.get('error_type', 'unknown')})",
        "fix the task-source configuration or credentials, then rerun `stagemesh init`",
    )
    classification_ok = github_classification.status not in {"failed", "partial", "write_authorization_required"}
    add(
        "github_issue_classification",
        classification_ok,
        github_classification.reason or github_classification.status,
        "authenticate the GitHub CLI and rerun `stagemesh init`, or provide STAGEMESH_GITHUB_TOKEN with Issues write permission",
    )
    blockers = [check for check in checks if check["status"] == "blocked"]
    return {"status": "ready" if not blockers else "needs_attention", "checks": checks, "blockers": blockers}


def command_init(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    runtime_dir(project).mkdir(parents=True, exist_ok=True)
    configured_github_source = _ensure_default_github_task_source(project)
    (
        providers_changed,
        registered_providers,
        available_providers,
        hardened_providers,
    ) = _ensure_provider_registry(project)
    authorization_before = tuple(load_config(project).authorized_providers or ())
    requested_providers = tuple(dict.fromkeys(args.authorize_provider or ()))
    if requested_providers:
        _write_provider_authorization(project, requested_providers)
    elif _interactive_init(args):
        _prompt_provider_authorization(project, available_providers)
    governance_changed = _configure_governance_profile(
        project,
        args.governance_profile,
        planner_provider=args.planner_provider,
        challenger_provider=args.challenger_provider,
        authority_id=args.approval_authority_id,
        approver_id=args.approver_id,
        available_providers=available_providers,
    )
    authorization_after = tuple(load_config(project).authorized_providers or ())
    store = Store(db_path(project))
    store.migrate()
    if authorization_after != authorization_before:
        record_audit(
            store,
            "provider.authorization_changed",
            {
                "actor": "stagemesh init",
                "before": list(authorization_before),
                "after": list(authorization_after),
                "added": [name for name in authorization_after if name not in authorization_before],
            },
        )
    if governance_changed:
        record_audit(
            store,
            "governance.profile_configured",
            {"actor": "stagemesh init", "profile": str(args.governance_profile)},
        )
    if args.task:
        store.upsert_task(args.task)
    source_sync: dict[str, str] = {"status": "synced"}
    config = load_config(project)
    github_auth_source = "configured" if config.github.token else "none"
    if (
        config.github.token is None
        and config.github.owner
        and config.github.repo
        and (_interactive_init(args) or args.use_gh_auth)
    ):
        token = github_cli_token()
        if token:
            config = replace(config, github=replace(config.github, token=token))
            github_auth_source = "gh_cli"
    try:
        if _sync_all_sources(store, project, config, getattr(args, "task", None)) is not None:
            source_sync = {"status": "deferred", "error_type": "github_source_unavailable"}
    except Exception as exc:  # noqa: BLE001 - initialization remains usable while an external task source is unavailable.
        source_sync = {"status": "deferred", "error_type": type(exc).__name__[:80]}
    schema_version = store.schema_version()
    store.close()
    requested_test_command = _split_setup_command(args.test_command) if args.test_command else None
    profile_status, profile_detail = ensure_profile(project, requested_test_command)
    if requested_test_command is None and _interactive_init(args):
        profile = load_profile(project) if profile_status != "invalid" else None
        if profile is not None and is_placeholder(profile):
            confirmed = _prompt_test_command(project)
            if confirmed:
                profile_status, profile_detail = ensure_profile(project, confirmed)
    github_classification = GitHubBootstrapResult("source_sync_deferred")
    if source_sync["status"] == "synced":
        store = Store(db_path(project))
        github_classification = classify_unlabeled_github_issues(store, project, config)
        if github_classification.changed:
            try:
                if _sync_all_sources(store, project, config, getattr(args, "task", None)) is not None:
                    source_sync = {"status": "deferred", "error_type": "github_source_unavailable"}
            except Exception as exc:  # noqa: BLE001 - labels are durable remotely; a later sync can recover local state.
                source_sync = {"status": "deferred", "error_type": type(exc).__name__[:80]}
        store.close()
    if profile_status == "invalid":
        print(f"warning: {profile_detail}", file=sys.stderr)
    registered = False
    if args.register:
        registry = GlobalRegistry(Path(args.registry).resolve())
        try:
            registry.register(ProjectRegistration(project.name, project, db_path(project)))
            registered = True
        except RegistryConflictError as exc:
            print(f"registry conflict: {exc}", file=sys.stderr)
            return 2
    if source_sync["status"] == "deferred":
        print(
            f"warning: task-source sync deferred ({source_sync['error_type']}); "
            "check the source configuration or retry initialization",
            file=sys.stderr,
        )
    readiness = _init_readiness(
        project,
        config,
        profile_status,
        profile_detail,
        registered_providers,
        source_sync,
        github_classification,
    )
    exit_code = 0 if readiness["status"] == "ready" or args.allow_incomplete else 2
    if args.json:
        print(
            json.dumps(
                {
                    "project": str(project),
                    "runtime": str(runtime_dir(project)),
                    "db": str(db_path(project)),
                    "schema_version": schema_version,
                    "registered": registered,
                    "profile": profile_status,
                    "github_task_source": "configured" if configured_github_source else "unchanged",
                    "github_auth_source": github_auth_source,
                    "provider_registry": {
                        "status": "updated" if providers_changed else "unchanged",
                        "registered": list(registered_providers),
                        "available": list(available_providers),
                        "hardened": list(hardened_providers),
                        "authorized": list(config.authorized_providers or ()),
                        "inactive_available": [
                            name for name in available_providers if name not in (config.authorized_providers or ())
                        ],
                        "provider_calls": 0,
                    },
                    "governance_profile": config.governance_profile,
                    "task_source_sync": source_sync,
                    "github_issue_classification": github_classification.to_dict(),
                    "readiness": readiness,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return exit_code
    if readiness["status"] == "ready":
        print(f"StageMesh is ready at {runtime_dir(project)}")
    else:
        qualifier = " (allowed by --allow-incomplete)" if args.allow_incomplete else ""
        print(f"StageMesh setup needs attention at {runtime_dir(project)}{qualifier}")
    if configured_github_source:
        print("configured GitHub task source with safe issue classification")
    if hardened_providers:
        print(
            "updated unsafe provider defaults saved by an older StageMesh release: "
            + ", ".join(hardened_providers)
        )
    if github_auth_source == "gh_cli":
        print("used the authenticated GitHub CLI for issue sync and bounded StageMesh label setup")
    if github_classification.status == "write_authorization_required":
        print(f"GitHub issue classification deferred: {github_classification.reason}")
    elif github_classification.changed:
        print(
            "classified previously-unlabeled GitHub issues in this init pass "
            f"(ready: {github_classification.ready_labeled}; needs triage: {github_classification.triage_labeled}; "
            f"failed: {github_classification.failed})"
        )
    if providers_changed:
        names = ", ".join(registered_providers) or "none"
        available = ", ".join(available_providers) or "none"
        authorized = ", ".join(config.authorized_providers or ()) or "none"
        print(
            "updated provider registry "
            f"(registered: {names}; available now: {available}; active: {authorized}; provider calls: 0)"
        )
    if governance_changed:
        print(
            f"configured governance profile {config.governance_profile} with accountable planning, "
            "independent challenge/review, and PR-only delivery"
        )
    if profile_status == "created":
        print(f"created default profile {profile_detail}")
    elif profile_status == "configured":
        print(f"configured project validation in {profile_detail}")
    if readiness["status"] != "ready":
        print("readiness blockers:")
        for blocker in readiness["blockers"]:
            print(f"- {blocker['name']}: {blocker['detail']}")
            print(f"  fix: {blocker['fix']}")
        if not args.allow_incomplete:
            print("StageMesh initialization is incomplete; `stagemesh run-window` will refuse until these blockers are fixed.")
            print("Fix the blockers and rerun `stagemesh init`; the default run window is usable only after initialization reports ready.")
    return exit_code


def stale_runtime_warning(project: Path, installed_version: str = __version__) -> str | None:
    """Actionable warning when the repo source declares a different version than the running installed package."""
    declared: list[tuple[str, str]] = []
    try:
        text = (project / "src" / "stagemesh" / "__init__.py").read_text(encoding="utf-8")
        match = re.search(r"^__version__\s*=\s*[\"']([^\"']+)[\"']", text, re.MULTILINE)
        if match:
            declared.append(("repository source", match.group(1)))
    except OSError:
        pass
    try:
        import tomllib

        data = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
        proj = data.get("project", {})
        if proj.get("name") == "stagemesh":
            configured = proj.get("version")
            if isinstance(configured, str):
                declared.append(("configured version", configured))
    except (OSError, ValueError):
        pass
    for label, version in declared:
        if version != installed_version:
            return (
                f"project-local StageMesh runtime is stale: installed {installed_version}, {label} {version}; "
                "run `python scripts/bootstrap_stagemesh.py` to update it"
            )
    return None


def _doctor_exit(args: argparse.Namespace, readiness: dict[str, object]) -> int:
    """Doctor reports and exits 0, except in --strict-live (release) mode, which fails closed when its requirement is not met."""
    strict_failures = [item for item in readiness["attention"] if "strict mode requires" in str(item)]  # type: ignore[union-attr]
    return 1 if getattr(args, "strict_live", False) and strict_failures else 0


def command_doctor(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    config = load_config(project)
    store = Store(db_path(project))
    store.migrate()
    backend = probe_backend(config.database_url, db_path(project))
    data = {
        "version": __version__,
        "executable_path": str(Path(sys.argv[0]).resolve()),
        "python_interpreter": sys.executable,
        "imported_package_path": str(Path(__file__).resolve().parent),
        "project": str(project),
        "worktree_root": str(config.runtime.worktree_root) if config.runtime else None,
        "legacy_worktree_roots": [str(path) for path in legacy_worktree_roots(project) if path.exists()],
        "db": str(db_path(project)),
        "schema_version": store.schema_version(),
        "config_source": str(config.source),
        "github_configured": config.github.configured,
        "backend": backend.name,
        "backend_available": backend.available,
        "development_status": "development" if "site-packages" not in __file__ else "installed",
        "platform": platform.platform(),
        "git_identity": identity_report(project),
        "provider_cooldowns": _json_safe_cooldowns(active_cooldowns(store, config.provider_failure_cooldown_seconds)),
        "provider_operator_pauses": operator_pause_rows(
            store, (adapter.name for adapter in adapters_from_config(config))
        ),
    }
    stale = stale_runtime_warning(project)
    if stale:
        data["stale_runtime_warning"] = stale
    from .readiness import build_readiness, format_readiness, gh_open_wave_prs

    readiness = build_readiness(
        store,
        project,
        config,
        version_warning=stale,
        list_prs=None if getattr(args, "no_network", False) else gh_open_wave_prs,
        strict_live=getattr(args, "strict_live", False),
    )
    data["readiness"] = readiness
    data["runtime_info"] = runtime_info()
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
        store.close()
        return _doctor_exit(args, readiness)
    print(f"version: {__version__}")
    print(f"executable path: {Path(sys.argv[0]).resolve()}")
    print(f"python interpreter: {sys.executable}")
    print(f"imported package path: {Path(__file__).resolve().parent}")
    for line in format_runtime(data["runtime_info"]):
        print(line)
    print(f"project: {project}")
    if config.runtime:
        print(f"worktree root: {config.runtime.worktree_root}")
    legacy = [path for path in legacy_worktree_roots(project) if path.exists()]
    if legacy:
        print("legacy worktree roots:")
        for path in legacy:
            print(f"  {path}")
    print(f"db: {db_path(project)}")
    print(f"schema version: {store.schema_version()}")
    print(f"config source: {config.source}")
    print(f"github configured: {config.github.configured}")
    print(f"backend: {backend.name}")
    print(f"backend available: {backend.available}")
    print(f"editable/development status: {'development' if data['runtime_info']['source_checkout'] else 'installed'}")
    if stale:
        print(f"warning: {stale}")
    print(f"platform: {platform.platform()}")
    for line in format_cooldowns(active_cooldowns(store, config.provider_failure_cooldown_seconds)):
        print(line)
    for line in format_operator_pauses(data["provider_operator_pauses"]):
        print(line)
    who = data["git_identity"]
    print(f"git identity: {who['name']} <{who['email']}> [{who['status']}]" + (f" via {who['origin']}" if who.get("origin") else ""))
    if who["problem"]:
        print(f"WARNING git identity: {who['problem']}")
    print()
    for line in format_readiness(readiness):
        print(line)
    store.close()
    return _doctor_exit(args, readiness)


def command_worktrees(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    try:
        actions = sweep_task_worktrees(project, store, dry_run=args.dry_run)
    finally:
        store.close()
    payload = {
        "dry_run": args.dry_run,
        "removed": sum(1 for item in actions if item["action"] == "REMOVED"),
        "retained": sum(1 for item in actions if item["action"] != "REMOVED"),
        "actions": actions,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"worktrees removed: {payload['removed']}")
    print(f"worktrees retained: {payload['retained']}")
    for item in actions:
        suffix = f" ({item['recovery_ref']})" if item.get("recovery_ref") else ""
        print(f"{item['action']}: {item['worktree']} - {item['reason']}{suffix}")
    return 0


class _SetupError(Exception):
    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


def _sync_all_sources(
    store: Store,
    project: Path,
    config,
    targeted_task_id: str | None,
    *,
    preserve_existing_dependencies: bool = False,
    integration_ref: str | None = None,
) -> str | None:
    return refresh_unscoped_sources(
        store, project, task_sources_from_config(config), targeted_task_id=targeted_task_id,
        preserve_existing_dependencies=preserve_existing_dependencies,
        integration_ref=integration_ref or config.integration_ref or _current_branch_ref(project),
    )


# Live provider acceptance in provider selection. Default queue runs only skip providers whose recorded live check failed; refusing
# providers that were never live-checked is opt-in (`queue-run --require-live-acceptance`), e.g. for release gating.
LIVE_ACCEPTANCE_SKIP_FAILED = "skip_failed"
LIVE_ACCEPTANCE_REQUIRED = "required"


def _live_acceptance_mode(args: argparse.Namespace, *, queue: bool) -> str | None:
    """How provider selection treats live acceptance for this run (see LIVE_ACCEPTANCE_*)."""
    if getattr(args, "require_live_acceptance", False):
        return LIVE_ACCEPTANCE_REQUIRED
    return LIVE_ACCEPTANCE_SKIP_FAILED if queue else None


def _live_acceptance_build_kwargs(mode: str | None) -> dict[str, str]:
    """Extra `_build_coordinator` keywords for live acceptance: none when it is ignored, so that path is called exactly as before."""
    return {} if mode is None else {"live_acceptance": mode}


def _refuse_paused_explicit_provider(args: argparse.Namespace, store: Store) -> bool:
    provider = getattr(args, "provider", None)
    if not provider or not is_provider_paused(store, provider):
        return False
    print(
        f"provider {provider} is paused by the operator; run `stagemesh provider resume {provider}`",
        file=sys.stderr,
    )
    return True


def _build_coordinator(
    args,
    project: Path,
    config,
    store: Store,
    target: TargetSelection | None,
    provider_log: ProviderLog | None = None,
    *,
    parallel: ParallelWiring | None = None,
    live_acceptance: str | None = None,
):
    """Wire provider adapters, router, reviewer and integrator; raises _SetupError after printing why.

    `live_acceptance` is None (live acceptance is ignored), LIVE_ACCEPTANCE_SKIP_FAILED (skip a provider whose recorded live check
    failed; one that was never checked stays eligible) or LIVE_ACCEPTANCE_REQUIRED (also refuse a provider with no passing live check).
    """
    if live_acceptance is None:
        live_acceptance = getattr(args, "live_acceptance", None)
    retained_only = getattr(args, "retained_stage_only", False)
    # Wire real provider adapters unless --dry-run is requested.
    executor = None
    reviewer = None
    chosen_provider = "fake"
    chosen_review_provider = "builtin-deterministic-fallback"
    independent_review_configured = False
    require_independent_review = False
    local_single_review = False
    integrator = None
    guard = None
    integration_ref = None
    info_extra: dict[str, object] = {}
    try:
        autonomy = load_settings(runtime_dir(project))
    except (OSError, ValueError) as exc:
        print(f"autonomy config error: {exc}", file=sys.stderr)  # fail closed: never silently run unsupervised
        raise _SetupError(2) from exc
    if autonomy.enabled:  # supervised runs fail closed if any runtime path resolves into another StageMesh checkout
        isolation = check_isolation(project, check_running_code=True, expected_code_checkout=autonomy.code_checkout)
        if not isolation.isolated:
            for finding in isolation.findings:
                print(f"isolation violation [{finding.code}]: {finding.message}", file=sys.stderr)
            raise _SetupError(2)
    if not getattr(args, "dry_run", False):
        require_independent_review = config.require_independent_review
        try:
            adapters = adapters_from_config(config)
        except ProviderValidationError as exc:
            print(f"provider config error: {exc}", file=sys.stderr)
            raise _SetupError(2) from exc
        adapter_by_name = {adapter.name: adapter for adapter in adapters}
        chosen_name = getattr(args, "provider", None)
        if chosen_name and chosen_name not in adapter_by_name:
            print(f"provider not found: {chosen_name}", file=sys.stderr)
            raise _SetupError(2)
        if _refuse_paused_explicit_provider(args, store):
            raise _SetupError(2)
        priorities = {n: spec.priority for n, spec in config.provider_specs.items() if spec.priority is not None}
        weights = {n: spec.weight for n, spec in config.provider_specs.items() if spec.weight is not None}
        weights.update(config.provider_weights)  # routing.provider_weights wins over a provider's own weight
        pools = configured_stage_pools(config, adapters, priorities=priorities)
        if chosen_name:  # an explicit --provider pins implementation to that one provider (no fallback)
            pools[IMPLEMENT] = (chosen_name,)
        pool = ProviderPool(
            adapters,
            pools,
            project=project,
            require_independent=require_independent_review,
            cooldown_seconds=config.provider_failure_cooldown_seconds,
            log=provider_log,
            policy=config.provider_selection_policy,
            weights=weights,
            priorities=priorities,
            limiter=parallel.limiter if parallel else None,
            active_selections=parallel.active_selections if parallel else None,
            selection_lock=parallel.selection_lock if parallel else None,
            require_live_acceptance=live_acceptance is not None,
            live_acceptance_ttl_seconds=config.live_acceptance_ttl_seconds,
            block_unproven=live_acceptance == LIVE_ACCEPTANCE_REQUIRED,
            allow_same_provider_model_independence=config.allow_same_provider_model_independence,
        )
        staged = config.routing_mode == RoutingMode.STAGED
        task_stage = None
        implementer = None
        if target:
            task_row = store.get_task(target.task_id)
            task_stage = str(task_row["stage"]) if task_row is not None else None
            latest_candidate = store.latest_candidate(target.task_id)
            implementer = str(latest_candidate["produced_by"]) if latest_candidate is not None else None
        ok, diagnostic, impl_verdicts, review_verdicts = pool.preflight_stage(
            store,
            task_stage or IMPLEMENT,
            target.task_id if target else None,
            implementer=implementer,
        )
        if not staged:
            ok = any(v.eligible for v in impl_verdicts)
            diagnostic = f"no implementation provider is available. IMPLEMENT pool: {describe_verdicts(impl_verdicts)}"
        temporary_queue_wait = (
            hasattr(args, "no_wait_for_providers") and not args.no_wait_for_providers
            and pool.next_retry_at(store, task_stage or IMPLEMENT, target.task_id if target else "", implementer) is not None
        )
        if not ok and not temporary_queue_wait and not retained_only:
            if target is not None and getattr(args, "json", False):
                stop_reason = "WAITING_FOR_REVIEW" if task_stage == REVIEW else "WAITING_FOR_CAPACITY"
                print(json.dumps({"stop_reason": stop_reason, "message": diagnostic}))
            else:
                print(diagnostic, file=sys.stderr)
            raise _SetupError(2)
        executor = PooledExecutor(pool)
        impl_eligible = [adapter_by_name[v.provider] for v in impl_verdicts if v.eligible]
        review_eligible = [adapter_by_name[v.provider] for v in review_verdicts if v.eligible]
        chosen_provider = pool.order(store, IMPLEMENT, impl_eligible)[0][0].name if impl_eligible else "deferred"
        if staged:
            if (
                require_independent_review and target is not None and getattr(args, "local_integration", False)
                and not getattr(args, "integration_ref", None) and not config.require_approved_spec
                and config.approval_authority is None and not autonomy.enabled
            ):
                from .provider_operations import delivery_operation_required

                local_single_review = not delivery_operation_required(
                    store, project, target.task_id, governance_profile=config.governance_profile,
                )
            reviewer = Reviewer(
                require_independent=require_independent_review,
                review_pool=pool,
                adverse_policy=config.adverse_review,
                separate_roles=require_independent_review and not local_single_review,
                local_single_review=local_single_review,
            )
            ordered_reviewers = [a.name for a in pool.order(store, REVIEW, review_eligible)[0]]
            chosen_review_provider = "dynamic-pool:" + ",".join(ordered_reviewers)
            independent_review_configured = True
        else:
            chosen_review_provider = "single-agent-deterministic-fallback"
            reviewer = Reviewer(
                provider_name=chosen_review_provider,
                require_independent=require_independent_review,
                adverse_policy=config.adverse_review,
            )
        info_extra.update(
            selection_policy=config.provider_selection_policy,
            implementation_pool=list(pools[IMPLEMENT]),
            review_pool=list(pools[REVIEW]),
            implementation_skipped=[v.to_dict() for v in impl_verdicts if not v.eligible],
            review_skipped=[v.to_dict() for v in review_verdicts if not v.eligible],
        )
        integration_ref = getattr(args, "integration_ref", None) or config.integration_ref or _current_branch_ref(project)
        if integration_ref is None:
            print("no integration_ref configured and the project has no current branch", file=sys.stderr)
            raise _SetupError(2)
        integrator = (
            SerializedIntegrator(
                integration_ref,
                require_independent_review,
                parallel.lock,
                max_rebases=config.parallel.integration_rebase_attempts,
                on_event=parallel.on_integration_event,
                retain_exact_candidate=retained_only,
            )
            if parallel
            else SerializedIntegrator(
                integration_ref,
                require_independent_review,
                IntegrationLock(runtime_dir(project) / "integration.lock"),
                max_rebases=config.parallel.integration_rebase_attempts,
                retain_exact_candidate=retained_only,
            )
        )
        if autonomy.enabled:
            guard = Supervisor(
                store,
                project,
                integration_ref=integration_ref,
                integration_policy=autonomy.integration_policy(),
                recovery_policy=autonomy.recovery_policy(),
                max_reconstructs=autonomy.max_reconstructs,
                hosted_ci=_github_hosted_ci(config),
            )
            if reviewer is not None:
                supervise_reviewer(reviewer, guard)  # only blocking in-scope findings can fail a candidate
            integrator = SupervisedIntegrator(
                guard,
                integration_ref,
                require_independent_review,
                parallel.lock if parallel else IntegrationLock(runtime_dir(project) / "integration.lock"),
                max_rebases=max(config.parallel.integration_rebase_attempts, SUPERVISED_MIN_REFRESH_ATTEMPTS),
                on_event=parallel.on_integration_event if parallel else None,
                retain_exact_candidate=retained_only,
            )
    elif parallel:  # --dry-run: evidence-only integration, still behind the lock
        integrator = SerializedIntegrator(None, False, parallel.lock)
    outbound_sync, outbound_sources = _github_outbound(config, store, dry_run=getattr(args, "dry_run", False))
    coord = Coordinator(
        store,
        project,
        executor=executor,
        reviewer=reviewer,
        integrator=integrator,
        target=target,
        require_independent_review=require_independent_review,
        adverse_policy=config.adverse_review if require_independent_review and not local_single_review else None,
        diagnosis_policy=_diagnosis_policy(config, project, {} if getattr(args, "dry_run", False) else adapter_by_name),
        budget_policy=BudgetPolicy.from_config(config.budgets),
        guard=guard,
        outbound_sync=outbound_sync,
        outbound_sources=outbound_sources,
        **({"worker_id": worker_id_for(target.task_id)} if parallel and target else {}),
    )
    info = {
        "provider": chosen_provider,
        "review_provider": chosen_review_provider,
        "independent_review_configured": independent_review_configured,
        "require_independent_review": require_independent_review,
        "integration_ref": integration_ref,
        **info_extra,
    }
    return coord, info


def _github_hosted_ci(config: StageMeshConfig) -> GitHubHostedCI | None:
    """Read-only hosted-CI observation for supervised runs, enabled only by explicit GitHub credentials."""
    github = config.github
    if not (github.owner and github.repo and github.token):
        return None
    return GitHubHostedCI(
        github.owner,
        github.repo,
        UrlLibGitHubTransport(github.token),
    )


def _github_outbound(config, store: Store, *, dry_run: bool):
    """Outbound DONE/BLOCKED sync for configured GitHub task sources; off for dry runs and when no token can write."""
    names = frozenset(source.name for source in config.task_sources if source.kind == "github")
    github = config.github
    if dry_run or not names or not (github.owner and github.repo and github.token):
        return None, frozenset()
    client = GitHubClient(github.owner, github.repo, UrlLibGitHubTransport(github.token))
    approver_id = None if config.approval_authority is None else config.approval_authority.approver_id
    return GitHubOutboundSync(store, client, approver_id=approver_id), names


def _reconcile_github_outbound(store: Store, sync, names: frozenset[str]) -> None:
    """Repair source delivery before selection, including when no coding task is eligible."""
    if sync is None or not names:
        return
    from .outbound_lifecycle import sync_outbound_outcomes

    sync_outbound_outcomes(store, sync, names, store.tasks(), {})


@dataclass
class ParallelWiring:
    """What every task of a parallel run shares: provider slots, the integration lock and the lifecycle sink."""

    limiter: ProviderLimiter
    lock: IntegrationLock
    on_integration_event: Callable[[str, str, dict[str, object]], None] | None = None
    active_selections: dict[tuple[str, str], int] = field(default_factory=dict)
    selection_lock: threading.Lock = field(default_factory=threading.Lock)


def _diagnosis_policy(config, project: Path, adapters: dict[str, object]) -> DiagnosisPolicy:
    """Stop-on-repeat policy from config; the separate diagnostic provider pass only exists when a provider is configured."""
    settings = config.diagnosis
    analyst = None
    if settings.provider and settings.dispatch != "never" and settings.provider in adapters:
        analyst = make_adapter_analyst(adapters[settings.provider], project)
    return DiagnosisPolicy(settings.repeat_threshold, settings.stop_on_repeat, settings.dispatch, analyst)


def command_diagnose(args: argparse.Namespace) -> int:
    """Read-only: why is this task failing? Summarizes the failing evidence, compares candidates and classifies the failure."""
    project = Path(args.project).resolve()
    config = load_config(project)
    store = Store(db_path(project))
    store.migrate()
    if store.get_task(args.task) is None:
        print(f"task does not exist: {args.task}", file=sys.stderr)
        store.close()
        return 2
    diagnosis = diagnose(store, args.task, project, args.threshold or config.diagnosis.repeat_threshold)
    if diagnosis is None:
        from .block_kinds import BlockKind, classify_block

        block = classify_block(store, args.task)
        browser_capture = None
        browser_decision = None
        browser_integrity_valid = None
        if block is not None and block.candidate_sha:
            browser = browser_evidence_context(store, project, args.task, block.candidate_sha)
            if browser is not None:
                browser_capture = browser
                browser_decision = browser.get("decision")
                browser_integrity_valid = browser.get("integrity_valid")
        store.close()
        if block is None:
            print(json.dumps({"task_id": args.task, "diagnosis": None}) if args.json else f"task {args.task}: no failed checks, stalled attempts, or recorded block to diagnose")
            return 0
        needs_browser = browser_evidence_required(block.reason, block.requirements)
        external_recommendation = (
            "The REVIEW-stage candidate will not rerun implementation. Run `stagemesh evidence capture-browser --help` "
            "to create no-window exact-candidate screenshots. StageMesh will not install a browser or project dependency."
            if browser_capture is None or browser_integrity_valid is False
            else (
                f"Verified capture {browser_capture.get('capture_id')} is ready; rerun the window for independent visual review. "
                f"Use `stagemesh evidence browser --task {args.task}` to inspect its paths."
                if browser_decision is None
                else (
                    f"Accountable browser evidence passed; run `stagemesh retry-task --task {args.task}`."
                    if browser_decision.get("decision") == "PASS"
                    else "Browser evidence failed and should already be routed to IMPLEMENT; run `stagemesh run-window` to remediate it."
                )
            )
        ) if needs_browser else (
            "Supply the recorded external evidence for the existing candidate, attach it to the governing task or review record, "
            f"then run `stagemesh retry-task --task {args.task}`. StageMesh will preserve the candidate and resume at the earliest "
            "incomplete stage; a REVIEW-stage candidate will not rerun implementation."
        )
        recommendations = {
            BlockKind.EXTERNAL_DEPENDENCY: external_recommendation,
            BlockKind.HUMAN_DECISION: "Record the requested owner decision in the governing task or specification, then retry the task.",
            BlockKind.POLICY_SAFETY: "Resolve and audit the recorded safety condition before explicitly retrying the task.",
            BlockKind.RECOVERABLE_OPERATIONAL: "Fix the recorded operational cause; the next run window can reconsider it within the bounded recovery budget.",
        }
        payload = {
            "task_id": args.task,
            "diagnosis": {
                "category": block.kind.value.lower(),
                "block_kind": block.kind.value,
                "summary": block.reason,
                "recommendation": recommendations[block.kind],
                "source": block.source,
                "stage": block.stage,
                "candidate_sha": block.candidate_sha,
                "failure_code": block.failure_code,
                "requirements": list(block.requirements),
                "browser_capture": browser_capture,
                "browser_decision": browser_decision,
            },
        }
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"task {args.task}")
            print(f"  current block: {block.kind.value}")
            if block.stage:
                print(f"  stage: {block.stage}")
            if block.candidate_sha:
                print(f"  candidate: {block.candidate_sha}")
            if block.failure_code:
                print(f"  failure code: {block.failure_code}")
            print(f"  why: {block.reason}")
            if block.requirements:
                print("  required before retry:")
                for requirement in block.requirements:
                    print(f"    - {requirement}")
            print(f"  next: {recommendations[block.kind]}")
        return 0
    provider = args.provider or config.diagnosis.provider
    if provider:  # an explicit operator request: run the separate read-only provider pass now
        try:
            adapters = {a.name: a for a in adapters_from_config(config)}
        except ProviderValidationError as exc:
            print(f"provider config error: {exc}", file=sys.stderr)
            store.close()
            return 2
        if provider not in adapters:
            print(f"provider not found: {provider}", file=sys.stderr)
            store.close()
            return 2
        if diagnosis.candidate_sha:
            diagnosis.provider_analysis = make_adapter_analyst(adapters[provider], project)(diagnosis, diagnosis.candidate_sha)
        if diagnosis.provider_analysis is None:
            print(f"diagnostic provider {provider} gave no usable answer; showing the recorded facts only", file=sys.stderr)
    store.close()
    if args.json:
        print(json.dumps(diagnosis.to_dict(), indent=2, sort_keys=True))
    else:
        print(f"task {args.task}")
        print("\n".join(diagnosis.format_lines()))
    return 0


def _repair_command(args: argparse.Namespace, action, *, read_only: bool = False) -> int:  # type: ignore[no-untyped-def]
    """Shared shell for the repair commands: open the store, run `action(store, project)`, report a refusal as exit 2."""
    project = Path(args.project).resolve()
    store = Store(db_path(project), read_only=read_only)
    if not read_only:
        store.migrate()
    try:
        report = action(store, project)
    except RecoveryRefusal as exc:
        print(json.dumps(exc.to_dict(), indent=2, sort_keys=True) if args.json else f"refused ({exc.code}): {exc}", file=None if args.json else sys.stderr)
        return 2
    finally:
        store.close()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0


def command_rebind_contract(args: argparse.Namespace) -> int:
    def run(store, project):  # type: ignore[no-untyped-def]
        report = rebind_contract(store, project, args.task, validate=args.validate, reason=args.reason, force=args.force,
                                 review_invariants=tuple(args.review_invariant), command_invariants=tuple(args.command_invariant),
                                 plan=args.plan, from_manifest=args.from_manifest, add_required_tests=args.add_required_tests,
                                 allow_workflow_modification=args.allow_workflow_modification)
        if report.get("plan"):
            if not args.json:
                print(f"task {args.task}: rebind plan only; no task, contract file, evidence or binding changed")
                for item in report["classification"]:
                    print(f"  invariant {item['index']} -> {item['kind']}: {item['original']}")
                print(f"  {len(report['invalidated_evidence'])} passed evidence row(s) would stop counting; --force required: {report['requires_force']}")
            return report
        if args.add_required_tests is not None and not report["digest_changed"]:
            if not args.json:
                print(f"task {args.task}: all supplied required checks are already bound")
            return report
        if not args.json:
            old, new = (report["old_digest"] or "none")[:12], report["new_digest"][:12]
            print(f"task {args.task}: contract rebound {old} -> {new} (version {report['old_version']} -> {report['new_version']})")
            if report["invalidated_evidence"]:
                print(f"  {len(report['invalidated_evidence'])} passed evidence row(s) no longer satisfy the task (kept as history)")
            if report["unblocked"]:
                print("  task unblocked with a fresh remediation budget")
            check = report["validation"]
            if check:
                print("  validation: " + (f"{check['status']}" + (" - advanced" if check["advanced"] else "") if check["ran"] else f"not run ({check['reason']})"))
            print(f"  stage/status: {report['stage']}/{report['status']}")
        return report

    return _repair_command(args, run)


def command_contract_check(args: argparse.Namespace) -> int:
    if not args.task and not args.file:
        print("contract-check needs --task or --file", file=sys.stderr)
        return 2
    project = Path(args.project).resolve()
    report = check_contract(project, args.task, Path(args.file) if args.file else None, require_spec=args.require_spec)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else "\n".join(format_report(report)))
    return 0 if report["ok"] else 2


class _ReadOnlySourceCache:
    """Small read-only adapter so workload-preflight cannot migrate or write the ledger."""

    def __init__(self, database: Path):
        self.conn: sqlite3.Connection | None = None
        if database.is_file():
            self.conn = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
            self.conn.row_factory = sqlite3.Row

    def source_state(self, source: str, source_id: str) -> dict[str, object]:
        if self.conn is None:
            return {}
        try:
            row = self.conn.execute(
                "SELECT state FROM source_cache WHERE source=? AND source_id=?",
                (source, source_id),
            ).fetchone()
        except sqlite3.Error:
            return {}
        if row is None:
            return {}
        try:
            state = json.loads(row["state"])
        except (TypeError, json.JSONDecodeError):
            return {}
        return state if isinstance(state, dict) else {}

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()


def command_workload_preflight(args: argparse.Namespace) -> int:
    """Read-only queue-wide authority and capability audit; never refreshes a source."""
    project = Path(args.project).resolve()
    cache = _ReadOnlySourceCache(db_path(project))
    try:
        report = preflight_workload(
            project,
            cache,
            Path(args.snapshot) if args.snapshot else None,
            required=True,
        )
    finally:
        cache.close()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif report.get("ok"):
        print(
            f"workload preflight passed at {report.get('base_revision')} "
            f"(snapshot {report.get('snapshot_digest')})"
        )
        print("counts: " + json.dumps(report.get("counts"), sort_keys=True))
    else:
        print("workload preflight blocked", file=sys.stderr)
        for error in report.get("errors", []):
            if isinstance(error, dict):
                print(f"  {error.get('code')}: {error.get('message')}", file=sys.stderr)
    return 0 if report.get("ok") else 2


def command_spec_audit(args: argparse.Namespace) -> int:
    """Read-only specification authority inventory and structural audit."""
    project = Path(args.project).resolve()
    config = load_config(project)
    policy = config.spec_governance
    if policy is None:
        print("spec audit error: configure spec_governance with an adapter and exact version pin", file=sys.stderr)
        return 2
    try:
        revision = GitWorkspace(project).head()
        adapter = resolve_pinned_adapter(
            policy.adapter,
            policy.version,
            contract_path=policy.contract_path,
        )
        validator = policy.openspec_validation
        validation = (
            run_openspec_validation(
                project,
                validator.command,
                expected_version=validator.expected_version,
                timeout_seconds=validator.timeout_seconds,
            )
            if validator is not None
            else None
        )
        report = spec_audit_report(
            project,
            adapter,
            project_revision=revision,
            openspec_validation=validation,
            risk_policy_fingerprint=policy.risk_policy_fingerprint,
            risk_classes=list(policy.risk_classes),
        )
    except (GitError, SpecAdapterError, OSError) as exc:
        print(f"spec audit error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_spec_audit(report)
    return 1 if report["status"] == "blocked" else 0


def _print_spec_audit(report: dict[str, object]) -> None:
    adapter = report["adapter"]
    counts = report["counts"]
    assert isinstance(adapter, dict) and isinstance(counts, dict)
    print(f"spec governance audit: {str(report['status']).upper()}")
    print(f"revision: {report['project_revision']}")
    print(f"adapter: {adapter['name']} {adapter['version']}")
    risk_policy = report.get("risk_policy")
    if isinstance(risk_policy, dict) and risk_policy.get("fingerprint"):
        print(
            "risk policy: "
            f"{risk_policy['fingerprint']}; classes={','.join(str(item) for item in risk_policy.get('classes', []))}"
        )
    else:
        print("risk policy: not configured")
    print(
        "authority: "
        f"active={counts['active_owners']} history={counts['historical_owners']} "
        f"pending={counts['pending_changes']}"
    )
    pending = report.get("pending_changes", [])
    if isinstance(pending, list) and pending:
        print("pending changes: " + ", ".join(str(item) for item in pending))
    blockers = report.get("blocking_findings", [])
    if isinstance(blockers, list) and blockers:
        print("blocking structural findings:")
        for item in blockers:
            print(f"  - {item}")
    else:
        print("blocking structural findings: none")
    findings = report.get("review_findings", [])
    if isinstance(findings, list) and findings:
        print("review findings:")
        for item in findings:
            print(f"  - {item}")
    else:
        print("review findings: none")
    validation = report.get("openspec_validation")
    if isinstance(validation, dict):
        print(
            "OpenSpec validation: "
            f"{'passed' if validation.get('ok') else 'failed'}; "
            f"version={validation.get('observed_version') or 'unavailable'}; "
            f"sync={validation.get('sync_status')}"
        )
    else:
        print("OpenSpec validation: not configured")
    print(f"next: {report['next_action']}")


def command_rebaseline_task(args: argparse.Namespace) -> int:
    def run(store, project):  # type: ignore[no-untyped-def]
        report = rebaseline_task(store, project, args.task, args.to, validate=args.validate, force=args.force, reason=args.reason)
        if not args.json:
            print(f"task {args.task}: baseline {report['old_baseline'][:12]} -> {report['new_baseline'][:12]} (against {args.to})")
            print(f"  changed files: {len(report['changed_files_before'])} -> {len(report['changed_files_after'])}")
            for path in report["removed_files"][:20]:
                print(f"    no longer in the task diff: {path}")
            check = report["validation"]
            if check:
                print("  validation: " + (f"{check['status']}" + (" - advanced" if check["advanced"] else "") if check["ran"] else f"not run ({check['reason']})"))
            print(f"  stage/status: {report['stage']}/{report['status']}")
        return report

    return _repair_command(args, run)


def command_finding_disposition(args: argparse.Namespace) -> int:
    from .review_disposition import DispositionError, record_disposition

    def run(store, project):  # type: ignore[no-untyped-def]
        try:
            report = record_disposition(
                store, args.task, args.finding, disposition=args.disposition, actor=args.actor,
                evidence_ref=tuple(args.evidence), rationale=args.rationale,
            )
        except DispositionError as exc:
            raise RecoveryRefusal("disposition_refused", str(exc)) from exc
        if not args.json:
            print(
                f"task {args.task}: finding {args.finding[:16]} {args.disposition} by {args.actor} "
                f"({report['support'].replace('_', ' ')}; evidence: {', '.join(args.evidence)})"
            )
        return report

    return _repair_command(args, run)


def command_delivery_unblock(args: argparse.Namespace) -> int:
    from .delivery_state import clear_external_block, externally_blocked

    def run(store, project):  # type: ignore[no-untyped-def]
        if os.environ.get("STAGEMESH_PROVIDER_PROCESS"):
            raise RecoveryRefusal("operator_decision", "clearing a delivery blocker is an operator decision; it cannot run inside a provider process")
        blocked = externally_blocked(store, args.task)
        if blocked is None:
            raise RecoveryRefusal("not_blocked", f"task {args.task} has no external delivery blocker on record")
        clear_external_block(store, args.task, args.actor, args.reason)
        if not args.json:
            print(f"task {args.task}: external delivery blocker cleared by {args.actor}; the next window retries publication once")
        return {"task_id": args.task, "cleared": blocked}

    return _repair_command(args, run)


def command_approve_planning(args: argparse.Namespace) -> int:
    def run(store, project):  # type: ignore[no-untyped-def]
        try:
            config = load_config(project)  # the operator's project root only; never a candidate worktree or --config
        except ConfigValidationError as exc:
            raise RecoveryRefusal("invalid_config", f"config is invalid, approval authority unknown: {exc}") from exc
        try:
            report = record_planning_approval(
                store,
                project,
                args.task,
                authority=config.approval_authority,
                require_challenge=config.require_plan_challenge,
            )
        except PlanningApprovalRefusal as exc:
            raise RecoveryRefusal(exc.code, str(exc), next_action=exc.next_action) from exc
        if not args.json:
            state = "recorded" if report["receipt_recorded"] else "already recorded"
            print(f"task {args.task}: planning approval {state} by {report['approver_id']} (receipt {report['receipt_id']})")
            print(f"  planning spec: {report['planning_spec_hash']}")
            print(f"  planning challenge: {report['planning_challenge_hash'] or 'not required'}")
            print(f"  contract: {report['contract_hash']}")
            print(f"  baseline: {report['baseline_sha']}")
            print(f"  authority: {report['authority_id']} ({report['authority_hash']})")
            print(f"  artifact: {report['approval_path']}")
        return report

    return _repair_command(args, run)


def command_attach_objective(args: argparse.Namespace) -> int:
    from .objective_attachment import ObjectiveAttachmentError, attach_objective
    from .objective_governance import ObjectiveGovernanceError
    from .workload_preflight import WorkloadPreflightError

    def run(store, project):  # type: ignore[no-untyped-def]
        try:
            report = attach_objective(store, project, args.task, args.objective, expected_attachment=args.expected_attachment)
        except (ObjectiveAttachmentError, WorkloadPreflightError) as exc:
            raise RecoveryRefusal(exc.code, str(exc)) from exc
        except ObjectiveGovernanceError as exc:
            raise RecoveryRefusal("objective_artifact_invalid", str(exc)) from exc
        except OSError as exc:
            raise RecoveryRefusal("objective_attachment_io_unavailable", str(exc)) from exc
        if not args.json:
            print(f"task {args.task}: attached to objective {args.objective}")
            print(f"  attachment: {report['attachment_digest']}")
            print(f"  approved by: {report['approver_id']}")
        return report

    return _repair_command(args, run)


def command_refresh_planning_challenge(args: argparse.Namespace) -> int:
    def run(store, project):  # type: ignore[no-untyped-def]
        try:
            report = retire_planning_challenge(store, project, args.task, reason=args.reason)
        except PlanningChallengeRefreshRefusal as exc:
            raise RecoveryRefusal(exc.code, str(exc)) from exc
        if not args.json:
            print(
                f"task {args.task}: non-accepting planning challenge retired "
                f"({report['retired_challenge_hash'][:12]})"
            )
            print(f"  preserved: {report['archive_path']}")
            print(f"  audit event: {report['audit_event_id']}")
            print(f"next: {report['next_action']}")
        return report

    return _repair_command(args, run)


def command_recover_infrastructure_operation(args: argparse.Namespace) -> int:
    from .provider_infrastructure_recovery import authorize, authorize_checkpoint
    from .provider_operations import OperationRefusal

    def run(store, project):  # type: ignore[no-untyped-def]
        try:
            if args.checkpoint is not None:
                if args.evidence_dir or args.supersede_grant or args.workload_seconds is None or args.inactivity_seconds is None or not args.remaining_work:
                    raise OperationRefusal("checkpoint_options_invalid")
                report = authorize_checkpoint(store, project, args.task, args.checkpoint, args.workload_seconds,
                                              args.inactivity_seconds, args.remaining_work, args.approve_digest)
            else:
                if not args.evidence_dir or any(value is not None for value in (args.workload_seconds, args.inactivity_seconds, args.remaining_work)):
                    raise OperationRefusal("infrastructure_recovery_options_invalid")
                report = authorize(store, project, args.task, Path(args.evidence_dir), args.approve_digest,
                                   supersede=args.supersede_grant)
        except OperationRefusal as exc:
            raise RecoveryRefusal(exc.code, str(exc)) from exc
        if not args.json:
            action = 'recorded' if report['recorded'] else 'preview'
            print(f"{action}: {report['approval_digest']}")
        return report

    return _repair_command(args, run, read_only=args.approve_digest is None)


def command_advance_baseline(args: argparse.Namespace) -> int:
    def run(store, project):  # type: ignore[no-untyped-def]
        report = advance_baseline(store, project, args.task, args.to, reason=args.reason, yes=args.yes)
        if not args.json:
            print(f"task {args.task}: baseline {report['old_baseline'][:12]} -> {report['new_baseline'][:12]} (against {report['target_ref']})")
            print(f"  worktree reset to the new base: {report['worktree']}")
            for ref in report["preserved_refs"]:
                print(f"  preserved: {ref}")
            if report["unblocked"]:
                print("  task unblocked with a fresh remediation budget")
            print(f"  stage/status: {report['stage']}/{report['status']}")
        return report

    return _repair_command(args, run)


def _runtime_provider_selection(
    config: StageMeshConfig, raw: str | None
) -> tuple[StageMeshConfig, tuple[str, ...]]:
    """Apply a run-scoped provider subset without changing the project configuration."""
    if raw is None:
        return config, ()
    requested_raw = [name.strip() for name in raw.split(",") if name.strip()]
    if not requested_raw:
        raise ConfigValidationError("--providers requires at least one comma-separated provider name")

    adapters = adapters_from_config(config)
    adapter_names = {adapter.name.casefold(): adapter.name for adapter in adapters}
    unknown = [name for name in requested_raw if name.casefold() not in adapter_names]
    if unknown:
        raise ConfigValidationError(
            "--providers references provider(s) that are not configured: " + ", ".join(dict.fromkeys(unknown))
        )
    requested = tuple(dict.fromkeys(adapter_names[name.casefold()] for name in requested_raw))
    effective = configured_stage_pools(config, adapters)
    enabled = set(effective[IMPLEMENT]) | set(effective[REVIEW])
    disabled = [name for name in requested if name not in enabled]
    if disabled:
        raise ConfigValidationError(
            "--providers can only select globally enabled providers; enable first in routing.pools: "
            + ", ".join(disabled)
        )
    selected = set(requested)
    pools = {
        stage: tuple(name for name in effective[stage] if name in selected)
        for stage in (IMPLEMENT, REVIEW)
    }
    if not pools[IMPLEMENT]:
        raise ConfigValidationError(
            "--providers leaves no capable provider in the IMPLEMENT pool"
        )
    return replace(config, provider_pools=pools), requested


def _wave_hooks(project: Path, store: Store, *, base_ref: str, staging_ref: str | None, advance_ref: str, local: bool, no_pr: bool,
                live_acceptance: str = LIVE_ACCEPTANCE_SKIP_FAILED, scope_id: str | None = None,
                providers: tuple[str, ...] = (), unattended: bool = False, draft_prs: bool = False):
    """The real hooks (child `continue` runs, baseline advance, PR opening, repo census, per-task safety checks) for a wave or window."""
    from .autonomy.gitfacts import GitFacts
    from .recovery import advance_baseline as advance_task_baseline
    from .survivor_wave import (
        WaveHooks,
        branch_tip,
        gh_pr_state,
        git_gh_pr_opener,
        git_repo_state,
        store_leftover,
        subprocess_task_runner,
    )

    facts = GitFacts(project)

    def advance(task_id: str) -> dict[str, object]:
        return advance_task_baseline(
            store, project, task_id, advance_ref, reason=f"survivor wave: baseline moved to {advance_ref}", yes=True
        )

    def task_runner(*, retained_stage_only: bool = False):
        return subprocess_task_runner(
            project, integration_ref=staging_ref, live_acceptance=live_acceptance, scope_id=scope_id, providers=providers,
            unattended=unattended, retained_stage_only=retained_stage_only, local_integration=local,
        )

    return WaveHooks(
        run_task=task_runner(),
        run_retained_stage=task_runner(retained_stage_only=True),
        advance_baseline=advance,
        open_pr=None if no_pr or local else git_gh_pr_opener(project, base=base_ref.removeprefix("refs/heads/"), draft=draft_prs),
        target_sha=lambda: facts.resolve(advance_ref),
        is_ancestor=facts.is_ancestor,
        repo_state=git_repo_state(store, project, base_ref),
        pr_state=gh_pr_state(project),
        main_sha=branch_tip(project, base_ref),
        leftover=store_leftover(store),
        retarget=lambda ref: _wave_hooks(
            project, store, base_ref=base_ref, staging_ref=ref, advance_ref=ref,
            local=local, no_pr=no_pr, live_acceptance=live_acceptance, scope_id=scope_id, providers=providers,
            unattended=unattended, draft_prs=draft_prs,
        ),
    )


def command_run_window(args: argparse.Namespace) -> int:
    from datetime import datetime

    from .baseline import resolve_integration_ref
    from .followup_scheduler import default_scheduler
    from .run_window import (
        Check,
        WindowOptions,
        allow_retained_stages,
        check_pr_window_baseline,
        format_left_alone,
        format_window_checks,
        format_window_report,
        parse_duration,
        planned_selection,
        preflight,
        provider_pool_check,
        resolve_merge_defaults,
        run_window,
    )
    from .survivor_wave import INTEGRATION_LOCAL, STAGING_REF, parse_task_ids, prepare_staging_ref

    try:
        duration = parse_duration(args.duration)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if ((args.concurrency is not None and args.concurrency < 1) or args.max_steps_per_task < 1
            or args.max_tasks < 1 or getattr(args, "verification_concurrency", 2) < 1):
        print("--concurrency, --verification-concurrency, --max-steps-per-task and --max-tasks must be at least 1", file=sys.stderr)
        return 2
    project = Path(args.project).resolve()
    if not args.plan and not (getattr(args, "label", None) is not None or getattr(args, "resume_scope", None)) and _ensure_default_github_task_source(project):
        print("migrated config: added GitHub task source for stagemesh:ready issues", file=sys.stderr)
    config = load_config(project)
    try:
        config, runtime_providers = _runtime_provider_selection(config, getattr(args, "providers", None))
    except ConfigValidationError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    missing_source = _missing_github_task_source_check(config, project)
    if missing_source is not None:
        payload = {"preflight": [missing_source], "would_run": [], "left_alone": {}, "ok": False}
        early_report = Path(args.report) if args.report else runtime_dir(project) / "reports" / "run-window" / f"{datetime.now():%Y%m%d-%H%M%S}.json"
        write_report = not args.plan or bool(args.report)
        if write_report:
            early_report.parent.mkdir(parents=True, exist_ok=True)
            early_report.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"[FAIL] {missing_source['name']}: {missing_source['detail']}")
            if write_report:
                print(f"report: {early_report}")
            print(f"next: {missing_source['fix']}")
        return 2
    try:
        merge_defaults = resolve_merge_defaults(config, args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    local = args.integration == INTEGRATION_LOCAL
    draft_prs = getattr(args, "draft_pr", False)
    if draft_prs and (local or args.no_pr or merge_defaults["auto_merge_ff"]):
        print("--draft-pr requires PR publication without automatic merging", file=sys.stderr)
        return 2
    base_ref = resolve_integration_ref(project, config.integration_ref) or "HEAD"
    if not local and not base_ref.startswith("refs/heads/"):
        print(f"PR mode needs the integration branch to be a local branch (refs/heads/...), got {base_ref}; use --integration local or set integration_ref", file=sys.stderr)
        return 2
    report_path = Path(args.report) if args.report else runtime_dir(project) / "reports" / "run-window" / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    options = WindowOptions(
        duration_seconds=duration,
        **merge_defaults,
        verification_concurrency=getattr(args, "verification_concurrency", 2),
        max_steps_per_task=args.max_steps_per_task,
        max_tasks=args.max_tasks,
        integration_mode=args.integration,
        open_prs=not args.no_pr,
        draft_prs=draft_prs,
        advance_baselines=not args.no_advance_baselines,
        ci_mode=getattr(args, "ci_mode", "batch" if getattr(args, "batch_ci", False) else "immediate"),
        batch_ci=getattr(args, "ci_mode", "") == "batch" or bool(getattr(args, "batch_ci", False)),
        strict_live=args.strict_live,
        allow_stale_runtime=args.allow_stale_runtime,
        tasks=parse_task_ids(args.tasks) if args.tasks else None,
        report_path=report_path,
        follow_up=args.follow_up,
        follow_up_interval_seconds=int(parse_duration(args.follow_up_interval)),
        follow_up_ttl_seconds=int(parse_duration(args.follow_up_ttl)),
        providers=runtime_providers,
    )
    store = Store(Path(":memory:") if args.plan else db_path(project))
    if args.plan and db_path(project).exists():
        persisted = sqlite3.connect(db_path(project).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            persisted.backup(store.conn)
        finally:
            persisted.close()
    store.migrate()
    try:
        startup_recoveries = []
        live_baseline = None if local or options.auto_merge_ff else check_pr_window_baseline(
            store, project, base_ref, plan=args.plan, startup_recoveries=startup_recoveries,
        )
        repository_ready = live_baseline is None or live_baseline.ok
        scope = None
        if repository_ready:
            try:
                scope = _prepare_selection_scope(
                    store,
                    project,
                    config,
                    args,
                    integration_ref=base_ref,
                    infer_unfinished=True,
                )
            except _SetupError as exc:
                return exc.code
            if scope is None:
                try:
                    _sync_all_sources(
                        store,
                        project,
                        config,
                        None,
                        preserve_existing_dependencies=True,
                        integration_ref=base_ref,
                    )
                except (SourceRefreshBusy, sqlite3.Error) as exc:
                    if isinstance(exc, SourceRefreshBusy):
                        check = Check(exc.code, False, str(exc), fix="stagemesh run-window")
                    else:
                        check = Check(
                            "source_refresh_incomplete", False,
                            f"source refresh incomplete ({type(exc).__name__}); no new work admitted",
                            fix="stagemesh run-window",
                        )
                    if args.json:
                        print(json.dumps({"preflight": [check.to_dict()], "would_run": [], "left_alone": {}, "ok": False}))
                    else:
                        print(f"[FAIL] {check.name}: {check.detail}", file=sys.stderr)
                    return 2
            else:
                options.required_label = scope.label
                options.scope_id = scope.id
        staging_ref = None if local else STAGING_REF
        hooks = _wave_hooks(
            project, store, base_ref=base_ref, staging_ref=staging_ref, advance_ref=base_ref if local else STAGING_REF, local=local, no_pr=args.no_pr,
            live_acceptance=LIVE_ACCEPTANCE_REQUIRED if options.strict_live else LIVE_ACCEPTANCE_SKIP_FAILED,
            scope_id=options.scope_id, providers=options.providers, unattended=True, draft_prs=options.draft_prs,
        )
        merger = None
        merger_error = None
        if options.auto_merge_ff:
            from .fast_forward import make_merger

            try:
                merger = (make_merger(store, project, base_ref, options.required_checks,
                                      policy="stagemesh", check_app_id=options.check_app_id)
                          if options.merge_policy == "stagemesh" else make_merger(store, project, base_ref, options.required_checks))
            except (OSError, RuntimeError, ValueError) as exc:
                merger_error = f"fast-forward adapter unavailable: {exc}"
        if args.plan:  # read-only: the same preflight (without recovering anything) and the same selection, nothing started
            checks, _ = preflight(
                store, project, config, options, base_ref=base_ref, provider_check=provider_pool_check, repo_state=hooks.repo_state, recover=False,
                checkout_ref=lambda: _current_branch_ref(project), live_baseline=live_baseline,
            )
            if options.auto_merge_ff:
                try:
                    policy_error = merger_error or merger.preflight()
                except Exception as exc:  # noqa: BLE001 -- a read-only policy probe must fail closed
                    policy_error = f"{type(exc).__name__}: {exc}"
                checks.append(Check("hosted_landing_policy", policy_error is None, policy_error or f"{options.merge_policy} guarded exact-candidate landing policy"))
            picked, skipped = [], {}
            if repository_ready:
                try:
                    retained_only = allow_retained_stages(store, project, options, checks)
                    picked, skipped = planned_selection(
                        store, options, project, config=config, base_ref=base_ref, retained_stage_only=retained_only,
                        implementation_only=any(check.approved_implementation_only for check in checks),
                    )
                except RuntimeError as exc:
                    checks.append(Check("staging", False, str(exc)))
            payload = {
                "preflight": [c.to_dict() for c in checks],
                "would_run": picked,
                "left_alone": skipped,
                "provider_selection": {
                    "requested": list(options.providers),
                    "implementation_pool": list(config.provider_pools.get(IMPLEMENT, ())),
                    "review_pool": list(config.provider_pools.get(REVIEW, ())),
                },
                **({"scope": args.scope_report} if scope is not None else {}),
                "ok": all(c.ok or not c.fatal for c in checks),
            }
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                for line in format_window_checks(checks, verbose=args.verbose):
                    print(line)
                print("would run: " + (", ".join(picked) or "nothing (no eligible work)"))
                if skipped:
                    print(format_left_alone(skipped, verbose=args.verbose))
            return 0 if payload["ok"] else 2
        if not args.no_progress:  # progress goes to stderr, so the report (and --json) on stdout is unchanged
            from .progress import ProgressReporter, with_progress

            reporter = ProgressReporter()
            hooks = with_progress(hooks, db_path(project), reporter, heartbeat_seconds=args.heartbeat)
            if merger is not None:
                merger.progress = reporter.line
        outbound_sync, outbound_names = (None, frozenset())
        if repository_ready:
            outbound_sync, outbound_names = _github_outbound(config, store, dry_run=False)
            _reconcile_github_outbound(store, outbound_sync, outbound_names)

        def on_merged(task_id: str) -> None:
            task = store.get_task(task_id)
            if outbound_sync is not None and task is not None:
                from .outbound_lifecycle import sync_outbound_outcomes

                sync_outbound_outcomes(store, outbound_sync, outbound_names, [task], {task_id: "DONE"})

        report = run_window(
            store,
            project,
            config,
            options,
            hooks,
            base_ref=base_ref,
            staging_ref=staging_ref,
            merge_pr=merger,
            merge_setup_error=merger_error,
            prepare_staging=None if local else (lambda: prepare_staging_ref(project, base_ref, STAGING_REF)),
            checkout_ref=lambda: _current_branch_ref(project),
            live_baseline=live_baseline,
            startup_recoveries=startup_recoveries,
            on_merged=on_merged,
            follow_up_scheduler=default_scheduler(project) if options.follow_up else None,
        )
    finally:
        store.close()
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True, default=str))
    else:
        print(format_window_report(report, verbose=args.verbose))
    if report.report_error:
        print(f"report not written: {report.report_error}", file=sys.stderr)
    return report.exit_code


def _activity_instant(value: str, field: str) -> datetime:
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ActivityQueryError(f"activity {field} must be an ISO-8601 instant with a UTC offset") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ActivityQueryError(f"activity {field} must include a UTC offset")
    try:
        return parsed.astimezone(UTC)
    except (OverflowError, ValueError) as exc:
        raise ActivityQueryError(f"activity {field} is outside the supported UTC range") from exc


def _activity_period_bounds(period: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Return a half-open UTC range from local calendar boundaries.

    Production boundaries let the operating system localize each midnight so a
    daylight-saving transition is not flattened to the current offset. Passing an
    aware ``now`` keeps the helper deterministic for tests and callers with an
    explicit zone.
    """
    if now is not None and (now.tzinfo is None or now.utcoffset() is None):
        raise ActivityQueryError("activity period clock must be timezone-aware")
    local_now = now if now is not None else datetime.now().astimezone()
    today = local_now.date()
    if period == "today":
        start_day, end_day = today, today + timedelta(days=1)
    elif period == "yesterday":
        start_day, end_day = today - timedelta(days=1), today
    elif period == "week":
        start_day = today - timedelta(days=today.weekday())
        end_day = start_day + timedelta(days=7)
    elif period == "month":
        start_day = date(today.year, today.month, 1)
        end_day = date(today.year + (1 if today.month == 12 else 0), 1 if today.month == 12 else today.month + 1, 1)
    else:
        raise ActivityQueryError("activity period must be one of: today, yesterday, week, month")

    def boundary(day: date) -> datetime:
        if now is None:
            localized = datetime.combine(day, time.min).astimezone()
        else:
            localized = datetime.combine(day, time.min, tzinfo=local_now.tzinfo)
        return localized.astimezone(UTC)

    return boundary(start_day), boundary(end_day)


def _activity_range(args: argparse.Namespace) -> tuple[datetime | None, datetime | None]:
    explicit = bool(args.since or args.until)
    selected = int(explicit) + int(bool(args.last)) + int(bool(args.period))
    if selected > 1:
        raise ActivityQueryError("use only one activity time selector: --since/--until, --last, or --period")
    if args.period:
        return _activity_period_bounds(args.period)
    if args.last:
        match = re.fullmatch(r"([1-9][0-9]*)[dD]", args.last.strip())
        if match is None:
            raise ActivityQueryError("activity --last must look like Nd, for example 7d")
        raw_days = match.group(1)
        if len(raw_days) > 5 or (len(raw_days) == 5 and raw_days > "36500"):
            raise ActivityQueryError("activity --last cannot exceed 36500d")
        days = int(raw_days)
        until = datetime.now(UTC)
        return until - timedelta(days=days), until
    return (
        _activity_instant(args.since, "since") if args.since else None,
        _activity_instant(args.until, "until") if args.until else None,
    )


def _activity_entry_text(entry: ActivityEntry) -> str:
    timestamp = entry.at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    fields = [
        timestamp,
        entry.kind,
        entry.state,
        f"id={entry.id}",
        f"task={entry.task_id or '-'}",
        f"stage={entry.stage or '-'}",
        f"status={entry.status or '-'}",
        f"provider={entry.provider or '-'}",
    ]
    if entry.source or entry.source_id or entry.source_status:
        fields.extend(
            (
                f"source={entry.source or '-'}",
                f"source_id={entry.source_id or '-'}",
                f"source_status={entry.source_status or '-'}",
            )
        )
    if entry.previous_source_status:
        fields.append(f"previous_source_status={entry.previous_source_status}")
    if entry.previous_task_status:
        fields.append(f"previous_task_status={entry.previous_task_status}")
    if entry.current_task_status:
        fields.append(f"current_task_status={entry.current_task_status}")
    if entry.rework_required:
        fields.append("rework_required=true")
    if entry.retry_kind:
        fields.extend((f"retry_kind={entry.retry_kind}", f"retry_state={entry.retry_state or '-'}"))
        if entry.retry_attempt is not None:
            fields.append(f"retry_attempt={entry.retry_attempt}/{entry.retry_limit}")
    if entry.evidence_kind:
        fields.extend(
            (
                f"evidence_kind={entry.evidence_kind}",
                f"evidence_status={entry.evidence_status or '-'}",
            )
        )
    detail = entry.title or entry.event_type or entry.result_code
    if detail:
        fields.append(detail)
    rendered = " ".join(fields)
    return "".join(char if char.isprintable() else f"\\u{ord(char):04x}" for char in rendered)


def _format_activity_page(page: ActivityPage) -> str:
    if not page.entries:
        return f"activity: no matching entries (total={page.total}, offset={page.offset})"
    lines = [(
        f"activity: showing {len(page.entries)} of {page.total} "
        f"(offset={page.offset}, limit={page.limit}, time_basis={page.time_basis})"
    )]
    lines.extend(_activity_entry_text(entry) for entry in page.entries)
    if page.next_offset is not None:
        lines.append(f"next: rerun with --offset {page.next_offset}")
    if page.truncated:
        lines.append("warning: retained activity was truncated by the bounded scan")
    return "\n".join(lines)


def command_activity(args: argparse.Namespace) -> int:
    from .api_server import serialize_page

    project = Path(args.project).resolve()
    activity_db = db_path(project)
    if not activity_db.is_file():
        print("activity error: activity store does not exist; run stagemesh init first", file=sys.stderr)
        return 2
    try:
        since, until = _activity_range(args)
        query = ActivityQuery(
            state=args.state,
            task_id=args.task_id,
            stage=args.stage,
            provider=args.provider,
            since=since,
            until=until,
            limit=args.limit,
            offset=args.offset,
            source=args.source,
            source_status=args.source_status,
            include_source_history=args.source_history,
            task_event=args.task_event,
            task_status=args.task_status,
            include_task_history=args.task_history,
            retry_kind=args.retry_kind,
            retry_state=args.retry_state,
            include_retry_history=args.retry_history,
            evidence_kind=args.evidence_kind,
            evidence_status=args.evidence_status,
            include_evidence_history=args.evidence_history,
        )
        connection = sqlite3.connect(f"{activity_db.as_uri()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            page = query_activity(SimpleNamespace(conn=connection), query)  # type: ignore[arg-type]
        finally:
            connection.close()
    except ActivityQueryError as exc:
        print(f"activity error: {exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("activity error: activity store is unavailable", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(serialize_page(page, version=5), indent=2, sort_keys=True))
    else:
        print(_format_activity_page(page))
    return 0


def command_activity_periods(args: argparse.Namespace) -> int:
    from .activity_periods import ActivityPeriodError, ActivityPeriodQuery, query_activity_periods
    from .api_server import serialize_period_report

    project = Path(args.project).resolve()
    activity_db = db_path(project)
    if not activity_db.is_file():
        print("activity periods error: activity store does not exist; run stagemesh init first", file=sys.stderr)
        return 2
    try:
        query = ActivityPeriodQuery(
            since=_activity_instant(args.since, "since"),
            until=_activity_instant(args.until, "until"),
            bucket=args.bucket,
            timezone=args.timezone,
            task_id=args.task_id,
            project=args.activity_project,
            source=args.source,
            limit=args.limit,
            offset=args.offset,
        )
        connection = sqlite3.connect(f"{activity_db.as_uri()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            report = query_activity_periods(SimpleNamespace(conn=connection), query)
        finally:
            connection.close()
    except (ActivityPeriodError, ActivityQueryError) as exc:
        print(f"activity periods error: {exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("activity periods error: activity store is unavailable", file=sys.stderr)
        return 2
    payload = serialize_period_report(report)
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(
        f"activity periods: {len(report.active_intervals)} active intervals; "
        f"{report.unavailable_tasks} tasks unavailable; timezone={report.timezone} bucket={report.bucket}"
    )
    for bucket in payload["series"]:
        print(
            f"{bucket['start']} opened={bucket['opened_occurrences']} "
            f"completed={bucket['completed_occurrences']}"
        )
    if report.truncated:
        print("warning: task scan was truncated; narrow the project/task/source filter")
    return 0


def command_efficiency(args: argparse.Namespace) -> int:
    from .efficiency import (
        ObservationError,
        efficiency_report,
        format_efficiency,
        import_operator_observation,
    )

    project = Path(args.project).resolve()
    observation = args.import_observation
    if observation is not None and args.task is not None:
        return _observation_import_result("TASK_SCOPE_UNSUPPORTED", args.json, failed=True)
    store = Store(db_path(project))
    store.migrate()
    try:
        try:
            providers = set(load_config(project).provider_commands) if args.task is None else None
        except (OSError, ValueError):
            if observation is not None:
                return _observation_import_result("PROVIDER_CONFIG_UNAVAILABLE", args.json, failed=True)
            providers = set()
        if observation is not None:
            try:
                result = import_operator_observation(store, Path(observation), providers or set())
            except ObservationError as exc:
                return _observation_import_result(str(exc), args.json, failed=True)
            return _observation_import_result(result, args.json)
        report = efficiency_report(
            store, args.task, observation_providers=providers, allocate_subscriptions=args.allocate_subscriptions,
        )
    finally:
        store.close()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print("\n".join(format_efficiency(report)))
    return 0


def _observation_import_result(result: str, as_json: bool, *, failed: bool = False) -> int:
    if as_json:
        print(json.dumps({"status": "REJECTED" if failed else result, **({"code": result} if failed else {})}))
    elif failed:
        print(f"observation import rejected ({result})", file=sys.stderr)
    else:
        print(f"observation {result.lower().replace('_', ' ')}")
    return 1 if failed else 0


def command_follow_up(args: argparse.Namespace) -> int:
    import subprocess

    from .delivery_followup import (
        GhHosting,
        cancel_follow_up,
        rearm_follow_up,
        repository_of,
        run_follow_up,
        validated_resume_argv,
    )
    from .follow_through import active_follow_ups
    from .followup_scheduler import default_scheduler

    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    try:
        if args.list:
            records = active_follow_ups(store)
            if args.json:
                print(json.dumps(records, indent=2, sort_keys=True, default=str))
            else:
                for record in records:
                    print(f"{record['key']}: task {record['task_id']} candidate {str(record['candidate_sha'])[:12]} scope {','.join(record.get('scope') or [])} pr {record.get('pr_url') or '-'}")
                if not records:
                    print("no active follow-ups")
            return 0
        if not args.key:
            print("--key is required (or use --list)", file=sys.stderr)
            return 2
        if (args.cancel or args.rearm) and os.environ.get("STAGEMESH_PROVIDER_PROCESS"):
            print("cancelling or re-arming a follow-up is an operator decision; it cannot run inside a provider process", file=sys.stderr)
            return 2
        scheduler = default_scheduler(project)

        def notify(key: str, message: str) -> None:
            print(f"[stagemesh follow-up {key}] {message}", flush=True)

        if args.rearm:
            task_id = rearm_follow_up(store, args.key)
            if task_id is None:
                print(f"no such follow-up, or it is still active (cancel it first): {args.key}", file=sys.stderr)
                return 2
            print(f"task {task_id}: the next `run-window --follow-up` arms a fresh follow-up")
            return 0
        if args.cancel:
            outcome = cancel_follow_up(store, args.key, scheduler, notify, args.reason)
        else:
            def runner(record: dict) -> int:
                limit = 1800 + 300
                done = subprocess.run(validated_resume_argv(record, project), cwd=project, capture_output=True, text=True, timeout=limit, check=False)
                if done.returncode:
                    print((done.stderr or done.stdout)[-300:], file=sys.stderr)
                return done.returncode

            outcome = run_follow_up(
                store, project, args.key, scheduler=scheduler, hosting=GhHosting(project), window_runner=runner, notify=notify,
                repository=repository_of(project),
            )
        if args.json:
            print(json.dumps(outcome.to_dict(), indent=2, sort_keys=True))
        elif not outcome.notified:
            print(f"[stagemesh follow-up {args.key}] {outcome.state}: {outcome.message}")  # the log line of a quiet wakeup
        return 2 if outcome.state == "unknown_follow_up" else 0
    finally:
        store.close()


def command_driver(args: argparse.Namespace) -> int:
    """Driver subcommands run unattended: provider authorization fails closed for them and for every child they start."""
    from . import provider_authorization

    previous = os.environ.get(provider_authorization.UNATTENDED_ENV)
    os.environ[provider_authorization.UNATTENDED_ENV] = "1"
    try:
        return _command_driver_logged(args)
    finally:
        if previous is None:
            os.environ.pop(provider_authorization.UNATTENDED_ENV, None)
        else:
            os.environ[provider_authorization.UNATTENDED_ENV] = previous


def _command_driver_logged(args: argparse.Namespace) -> int:
    """Run a driver subcommand; `tick --log-file` appends all of its output to that file (the scheduled action has no shell)."""
    import contextlib

    log_file = getattr(args, "log_file", None)
    if not log_file:
        return _command_driver(args)
    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", buffering=1) as handle, contextlib.redirect_stdout(handle), contextlib.redirect_stderr(handle):
        try:
            return _command_driver(args)
        except Exception:  # noqa: BLE001 -- a scheduled action has no console; the log is the only place the failure can land
            import traceback

            traceback.print_exc(file=handle)
            return 1


def _real_provider_auth_blockers(project: Path) -> list[str]:
    """Why real coding CLIs may not run unattended: API billing in the environment, or a non-subscription login. Empty when fine
    or when no real CLI is configured (mock acceptance projects). Makes no model call."""
    from . import provider_auth, provider_authorization
    from .config import load_config as load_project_config
    from .providers import RuntimeCommandAdapter, _mark_authorization, adapters_from_config

    config = load_project_config(project)
    adapters = adapters_from_config(config)
    researchers = {
        (adapter.research.name, adapter.research.command)
        for adapter in adapters if adapter.research is not None and not adapter.denied and "code" in adapter.capabilities
    }
    research_adapters = _mark_authorization([RuntimeCommandAdapter(name, command) for name, command in researchers], config)
    adapters += research_adapters
    every_command = [command for adapter in adapters for command in adapter.all_commands()]
    if not provider_auth.uses_real_providers(every_command):
        return []
    if config.authorized_providers is None:
        return ["no explicit provider allowlist: add authorization.unattended_providers to .stagemesh/config.json (installing a CLI does not authorize it)"]
    authorized = [adapter for adapter in adapters if not adapter.denied]
    blockers = [f"{adapter.name}: {adapter.denied}" for adapter in adapters if adapter.denied and adapter.name in config.authorized_providers]
    blockers += [f"research provider {adapter.name}: {adapter.denied}" for adapter in research_adapters if adapter.denied]
    names = [name for name in config.authorized_providers if name in provider_auth.PROVIDERS]
    unverifiable = [
        f"{name}: billing mode cannot be verified without a model call, so it cannot be authorized for unattended use"
        for name in config.authorized_providers
        if name in ("codex", "claude", "grok", "agy") and name not in provider_auth.PROVIDERS
    ]
    blockers += unverifiable
    for adapter in authorized:
        if adapter.name == "codex":
            for capability in ("code", "review"):
                if adapter.name in config.authorized_providers and provider_authorization.pinned_model(adapter.command_for(capability)) is None:
                    blockers.append(
                        "codex model is not pinned: the CLI's default model depends on its version and sign-in and was rejected in the first live trial; "
                        "set providers.codex.command with --model taken from a project where Codex works"
                    )
                    break
    if not provider_auth.uses_real_providers([c for a in authorized for c in a.all_commands()]):
        return blockers
    executables = {}
    for adapter in authorized:
        if adapter.name in provider_auth.PROVIDERS:
            executables[adapter.name] = tuple(dict.fromkeys((
                *executables.get(adapter.name, ()),
                *(adapter.command_for(capability)[0] for capability in ("code", "review") if capability in adapter.capabilities),
            )))
    report = provider_auth.check(names, executables=executables, require_installed=True)
    return blockers + ([] if report["ok"] else [str(item) for item in report["blockers"]])


def _stopped_config(project: Path):
    """Mark the driver stopped. A missing or unreadable config is reported, not fatal: stop and uninstall must still remove the schedule."""
    from . import continuous_driver

    try:
        return continuous_driver.set_state(project, "stopped")
    except continuous_driver.DriverConfigError as exc:
        print(f"driver warning: {exc}; removing the schedule anyway", file=sys.stderr)
        return None


def command_test_observation(args: argparse.Namespace) -> int:
    """Emit the one validated marker format consumed by CI diagnosis."""
    from .autonomy.ci_diagnosis import TestObservation, emit_test_observation

    try:
        emit_test_observation(
            TestObservation(
                test_id=args.test_id,
                test_path=args.test_path,
                expected=args.expected,
                observed_failure_code=args.failure_code,
                provider_made_change=args.provider_made_change,
            )
        )
    except ValueError as exc:
        print(f"test observation error: {exc}", file=sys.stderr)
        return 2
    return 0


def _resolved_driver_install_config(project: Path, args: argparse.Namespace):
    """Resolve legacy defaults, an explicit project profile, then explicit CLI overrides."""
    from . import continuous_driver
    from .run_window import parse_duration

    profile = None
    if args.use_project_config:
        profile = load_config(project).driver
        if profile is None:
            raise continuous_driver.DriverConfigError(
                "--use-project-config requires a driver object in .stagemesh/config.json"
            )
    defaults = profile or SimpleNamespace(
        interval_seconds=600,
        window_seconds=2700,
        concurrency=2,
        max_tasks=10,
        max_steps_per_task=8,
        max_consecutive_failures=3,
        auto_merge_ff=False,
        strict_live=False,
        integration="pr",
    )
    interval = defaults.interval_seconds if args.interval is None else int(parse_duration(args.interval))
    window = defaults.window_seconds if args.window_duration is None else int(parse_duration(args.window_duration))
    return continuous_driver.DriverConfig(
        project=str(project),
        state="paused",
        interval_seconds=interval,
        window_seconds=window,
        concurrency=defaults.concurrency if args.concurrency is None else args.concurrency,
        max_tasks=defaults.max_tasks if args.max_tasks is None else args.max_tasks,
        max_steps_per_task=(
            defaults.max_steps_per_task if args.max_steps_per_task is None else args.max_steps_per_task
        ),
        max_consecutive_failures=(
            defaults.max_consecutive_failures
            if args.max_consecutive_failures is None
            else args.max_consecutive_failures
        ),
        auto_merge_ff=defaults.auto_merge_ff if args.auto_merge_ff is None else args.auto_merge_ff,
        strict_live=defaults.strict_live if args.strict_live is None else args.strict_live,
        integration=defaults.integration if args.integration is None else args.integration,
    ).validate(project)


def _driver_install_plan(project: Path, config: object) -> dict[str, object]:
    from dataclasses import asdict

    from . import continuous_driver
    from .driver_scheduler import driver_command

    return {
        "planned": True,
        "config": asdict(config),
        "scheduler": {
            "command": driver_command(project),
            "interval_seconds": config.interval_seconds,
            "execution_limit_seconds": continuous_driver.scheduler_limit_seconds(config),
        },
        "writes": [],
        "provider_calls": 0,
    }


def _command_driver(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from . import continuous_driver
    from .driver_scheduler import DriverSchedulerError, default_driver_scheduler, driver_command

    project = Path(args.project).resolve()
    prepared = None
    if args.driver_command == "install":
        try:
            prepared = _resolved_driver_install_config(project, args)
        except (continuous_driver.DriverConfigError, ConfigValidationError, ValueError) as exc:
            print(f"driver error: {exc}", file=sys.stderr)
            return 2
        if args.plan:
            payload = _driver_install_plan(project, prepared)
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True, default=str))
            else:
                print("local continuous driver install plan (read-only)")
                print("command: " + " ".join(str(part) for part in payload["scheduler"]["command"]))
                print(
                    f"interval: {payload['scheduler']['interval_seconds']}s; "
                    f"window: {payload['config']['window_seconds']}s; "
                    f"tasks/concurrency: {payload['config']['max_tasks']}/{payload['config']['concurrency']}"
                )
            return 0
    store = Store(db_path(project))
    store.migrate()
    scheduler = default_driver_scheduler(project)
    try:
        if args.driver_command == "install":
            if not args.acknowledge_provider_use:
                print(
                    "refusing persistent startup without --acknowledge-provider-use; scheduled windows may invoke configured providers",
                    file=sys.stderr,
                )
                return 2
            if scheduler is None:
                print("the local continuous driver currently supports Windows Task Scheduler only", file=sys.stderr)
                return 2
            blockers = _real_provider_auth_blockers(project)
            if blockers:
                print(
                    "refusing persistent real-provider startup: "
                    + "; ".join(blockers)
                    + " (no model call was made; fix the login or the environment, then install again)",
                    file=sys.stderr,
                )
                return 2
            assert prepared is not None
            try:
                previous = continuous_driver.load_config(project)
            except continuous_driver.DriverConfigError:
                previous = None
            continuous_driver.save_config(project, prepared)
            try:
                handle = scheduler.ensure(
                    driver_command(project),
                    prepared.interval_seconds,
                    continuous_driver.scheduler_limit_seconds(prepared),
                )
            except DriverSchedulerError:
                if previous is not None:
                    continuous_driver.save_config(project, previous)  # a failed install must not pause a working driver
                raise  # with no previous driver the paused config stays: inert, and `driver resume` retries the schedule
            config = continuous_driver.DriverConfig(**{**asdict(prepared), "state": "running"})
            continuous_driver.install(store, project, config, handle)
            payload = {"installed": True, "handle": handle, "config": asdict(config)}
        elif args.driver_command == "tick":
            blockers = _real_provider_auth_blockers(project)
            if blockers:  # never fall back to metered billing: stop the driver loudly and keep every task as it was
                detail = "provider authentication blocked: " + "; ".join(blockers)
                tick_id = uuid.uuid4().hex
                continuous_driver.record_audit(
                    store, continuous_driver.TICK_FINISHED, {"tick_id": tick_id, "state": "blocked", "exit_code": None, "detail": detail}
                )
                payload = continuous_driver.DriverTick(tick_id, "blocked", None, None, detail).to_dict()
            else:
                payload = continuous_driver.run_tick(store, project).to_dict()
        elif args.driver_command == "status":
            config = continuous_driver.load_config(project)
            exists = scheduler.exists(scheduler.handle) if scheduler is not None else None
            payload = continuous_driver.status(store, project, schedule_exists=exists)
            payload["config"] = asdict(config)
        elif args.driver_command == "pause":
            from .parallel import request_queue_control

            continuous_driver.set_state(project, "paused")
            request_queue_control(store, "paused", args.reason)
            continuous_driver.record_state(store, "paused", args.reason)
            payload = continuous_driver.status(
                store,
                project,
                schedule_exists=scheduler.exists(scheduler.handle) if scheduler is not None else None,
            )
        elif args.driver_command == "resume":
            from .parallel import request_queue_control

            current = continuous_driver.load_config(project)
            blockers = _real_provider_auth_blockers(project)
            if blockers:
                raise continuous_driver.DriverConfigError("provider authentication blocked: " + "; ".join(blockers))
            child_state, _child_identity = continuous_driver.child_owner_state(project)
            if child_state == "ORPHANED":
                continuous_driver.release_orphaned_child(project)
            elif child_state is not None:
                raise continuous_driver.DriverConfigError(
                    f"cannot resume while prior run-window process identity is {child_state}"
                )
            if scheduler is None:
                raise continuous_driver.DriverConfigError(
                    "Windows Task Scheduler is unavailable; the driver cannot resume persistently"
                )
            handle = scheduler.ensure(
                driver_command(project), current.interval_seconds, continuous_driver.scheduler_limit_seconds(current)
            )
            config = continuous_driver.set_state(project, "running")
            request_queue_control(store, "resumed", args.reason)
            continuous_driver.record_state(store, "running", args.reason)
            payload = continuous_driver.status(store, project, schedule_exists=scheduler.exists(handle))
        elif args.driver_command == "stop":
            from .parallel import request_queue_control

            config = _stopped_config(project)  # an unreadable config must not keep the schedule alive
            request_queue_control(
                store,
                "stopping",
                args.reason,
                terminate_running=args.terminate_running,
            )
            continuous_driver.record_state(store, "stopped", args.reason)
            handle = scheduler.handle if scheduler is not None else None
            if scheduler is not None and scheduler.exists(handle):
                scheduler.remove(handle)
                continuous_driver.record_descheduled(store, handle)
            payload = {
                **(
                    continuous_driver.status(
                        store,
                        project,
                        schedule_exists=False if scheduler is not None else None,
                    )
                    if config is not None
                    else {"installed": False, "state": "stopped", "schedule_exists": False if scheduler is not None else None}
                ),
                "config": None if config is None else asdict(config),
            }
        else:
            from .parallel import request_queue_control

            config = _stopped_config(project)
            request_queue_control(store, "stopping", args.reason, terminate_running=False)
            continuous_driver.record_state(store, "stopped", args.reason)
            handle = scheduler.handle if scheduler is not None else None
            if scheduler is not None and scheduler.exists(handle):
                scheduler.remove(handle)
                continuous_driver.record_descheduled(store, handle)
            try:
                continuous_driver.remove_config(project)
            except continuous_driver.DriverConfigError:
                pass
            payload = {
                "installed": False,
                "state": "uninstalled",
                "schedule_exists": False if scheduler is not None else None,
                "preserved": [
                    str(project / ".stagemesh" / "stagemesh.sqlite3"),
                    str(project / ".stagemesh" / "driver" / "driver.log"),
                ],
                "previous_config": None if config is None else asdict(config),
            }
    except (continuous_driver.DriverConfigError, DriverSchedulerError, ValueError) as exc:
        print(f"driver error: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    elif args.driver_command == "tick":
        print(f"driver tick: {payload['state']} - {payload['detail']}")
    else:
        print(f"local continuous driver: {payload.get('state', 'running')}")
        if payload.get("handle"):
            print(f"schedule: {payload['handle']}")
        if payload.get("latest_tick"):
            print(f"last tick: {payload['latest_tick']['state']} - {payload['latest_tick']['detail']}")
    return 1 if payload.get("state") in {"blocked", "crashed", "timeout"} else 0


def command_survivor_wave(args: argparse.Namespace) -> int:
    from .baseline import resolve_integration_ref
    from .runtime_freshness import check_runtime
    from .survivor_wave import (
        INTEGRATION_LOCAL,
        STAGING_REF,
        format_report,
        parse_task_ids,
        prepare_staging_ref,
        run_wave,
    )

    task_ids = parse_task_ids(args.tasks)
    if not task_ids:
        print("--tasks needs at least one task id", file=sys.stderr)
        return 2
    if args.concurrency < 1 or args.max_steps_per_task < 1:
        print("--concurrency and --max-steps-per-task must be at least 1", file=sys.stderr)
        return 2
    project = Path(args.project).resolve()
    local = args.integration == INTEGRATION_LOCAL
    base_ref = resolve_integration_ref(project, load_config(project).integration_ref) or "HEAD"
    if not local and not base_ref.startswith("refs/heads/"):
        print(f"PR mode needs the integration branch to be a local branch (refs/heads/...), got {base_ref}; check out a branch, set integration_ref in .stagemesh/config.json, or use --integration local", file=sys.stderr)
        return 2
    runtime = check_runtime(project)
    if runtime.stale:
        print(f"warning: {runtime.message}", file=sys.stderr)
    if not local and _current_branch_ref(project) != base_ref:
        print(
            f"survivor wave not started: the project checkout is on {_current_branch_ref(project) or 'a detached HEAD'}, not {base_ref}. "
            "New task worktrees start from the checked-out commit, so PR branches would carry its unmerged commits. "
            f"Run: git switch {base_ref.removeprefix('refs/heads/')}",
            file=sys.stderr,
        )
        return 2
    store = Store(db_path(project))
    store.migrate()
    staging_ref: str | None = None
    if not local:
        try:
            prepare_staging_ref(project, base_ref, STAGING_REF)
        except RuntimeError as exc:
            store.close()
            print(f"survivor wave not started: {exc}", file=sys.stderr)
            return 2
        staging_ref = STAGING_REF
    land_ref = base_ref if local else str(staging_ref)  # where finished work lands, and so what stale baselines are advanced to
    hooks = _wave_hooks(project, store, base_ref=base_ref, staging_ref=staging_ref, advance_ref=args.to or land_ref, local=local, no_pr=args.no_pr)
    try:
        report = run_wave(
            store,
            task_ids,
            hooks,
            concurrency=args.concurrency,
            max_steps=args.max_steps_per_task,
            advance_baselines=not args.no_advance_baselines,
            open_prs=not args.no_pr,
            stop_on_blocked=args.stop_on_blocked,
            integration_mode=args.integration,
            staging_ref=staging_ref,
            project=project,
        )
    finally:
        store.close()
    report.runtime = runtime.to_dict()
    payload = report.to_dict()
    if args.report:
        Path(args.report).write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(format_report(report))
    return 0 if report.ok else 1


def command_task_doctor(args: argparse.Namespace) -> int:
    def run(store, project):  # type: ignore[no-untyped-def]
        report = task_doctor(store, project, args.task, args.to, load_config(project).diagnosis.repeat_threshold)
        if not args.json:
            print(format_doctor(report))
        return report

    return _repair_command(args, run)


def command_task_timing(args: argparse.Namespace) -> int:
    def run(store, project):  # type: ignore[no-untyped-def]
        if store.get_task(args.task) is None:
            raise RecoveryRefusal("unknown_task", f"no task {args.task}")
        timing = task_timing(store, args.task)
        if not args.json:
            print(format_task_timing(timing, verbose=args.verbose))
        return timing

    return _repair_command(args, run)


def command_handoff_export(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    document = build_handoff(project, integration_ref=args.to)
    path = write_handoff(document, project, Path(args.out) if args.out else None, force=args.force)
    relative = path.relative_to(project).as_posix()
    if args.json:
        print(json.dumps({"path": relative, "schema": document["schema"], "bytes": path.stat().st_size, "warnings": document["warnings"]}, indent=2, sort_keys=True))
        return 0
    print(f"wrote handoff package to {relative}")
    for warning in document["warnings"]:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


class _SingleLabelAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error("--label accepts one label; repeated labels have no implicit ANY/ALL semantics")
        setattr(namespace, self.dest, values)


def _label_selector(args: argparse.Namespace) -> tuple[str | None, str | None]:
    """The operator's exact-label run selector and an error message when it is unusable."""
    raw = getattr(args, "label", None)
    if raw is None:
        return None, None
    label = raw.strip()
    return (label or None), (None if label else "--label must not be empty")


def _selection_policy(config: StageMeshConfig, args: argparse.Namespace) -> TaskSelectionConfig:
    label, _ = _label_selector(args)
    return replace(config.task_selection, required_label=label) if label else config.task_selection


def _prepare_selection_scope(
    store,
    project,
    config,
    args,
    *,
    task_id=None,
    integration_ref=None,
    infer_unfinished=False,
):
    from .selection_scope import ScopeError, attach, preview, refresh, resolve_scope

    try:
        if (getattr(args, "label", None) is not None or getattr(args, "resume_scope", None)) and (
                getattr(args, "focus", None) or getattr(args, "sprint", None) or getattr(args, "once", False)):
            raise ScopeError("saved label scope cannot be combined with --focus, --sprint or --once")
        scope = resolve_scope(store, label=getattr(args, "label", None), resume=getattr(args, "resume_scope", None),
            clear=getattr(args, "clear_label", False), task_id=task_id,
            preview=getattr(args, "plan", False), infer_unfinished=infer_unfinished)
        if scope is not None:
            if getattr(args, "focus", None) or getattr(args, "sprint", None) or getattr(args, "once", False):
                raise ScopeError("saved label scope cannot be combined with --focus, --sprint or --once")
            args.label = scope.label
            args.resume_scope = scope.id
            attach(store, project, config, scope, integration_ref=integration_ref)
            if not getattr(args, "plan", False):
                from .run_ready import _recover_all_dead
                _recover_all_dead(store)
            refresh(store)
            args.scope_report = preview(store, project, _selection_policy(config, args))
        return scope
    except ScopeError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"refused": True, "stop_reason": "REFUSED:selection_scope", "message": str(exc)}))
        else:
            print(str(exc), file=sys.stderr)
        raise _SetupError(2) from exc


def command_continue(args: argparse.Namespace) -> int:
    if getattr(args, "retained_stage_only", False) and (not args.task or args.once or args.parallel is not None):
        print("the retained-stage child requires one targeted supervised task", file=sys.stderr)
        return 2
    label, label_error = _label_selector(args)
    if label_error or (label and getattr(args, "once", False)):
        print(label_error or "--label selects the supervised or --parallel task flow and cannot be combined with --once", file=sys.stderr)
        return 2
    parallel = getattr(args, "parallel", None)
    if parallel is not None:
        if parallel < 1:
            print("--parallel must be at least 1", file=sys.stderr)
            return 2
        if parallel > 1:
            conflicts = [flag for flag, on in (("--task", getattr(args, "task", None)), ("--choose", getattr(args, "choose", False)), ("--once", getattr(args, "once", False))) if on]
            if conflicts:
                print(f"--parallel selects tasks automatically and cannot be combined with {', '.join(conflicts)}", file=sys.stderr)
                return 2
            return command_run_parallel(args)
    project = Path(args.project).resolve()
    targeted_task_id = getattr(args, "task", None) or getattr(args, "task_id", None)
    targeted_mode = targeted_task_id is not None
    if targeted_task_id is not None and not str(targeted_task_id).strip():
        print("target task id must not be empty", file=sys.stderr)
        return 2
    if targeted_task_id is not None and not getattr(args, "integration_ref", None):
        resume_command = _pr_window_resume_command(project, str(targeted_task_id))
        if resume_command:
            print(
                "targeted continue refused: this task belongs to a PR-mode run-window; "
                "plain continue would bypass PR publication. Resume it with:\n" + resume_command,
                file=sys.stderr,
            )
            return 2
    if not getattr(args, "once", False):
        return command_run_ready(args)  # default: supervise one task to completion; --once keeps the single tick
    target = TargetSelection(str(targeted_task_id)) if targeted_task_id is not None else None
    config = load_config(project)
    try:
        config, _ = _runtime_provider_selection(config, getattr(args, "providers", None))
    except ConfigValidationError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    store = Store(db_path(project))
    store.migrate()
    integration_override = getattr(args, "integration_ref", None)
    _sync_all_sources(store, project, config, targeted_task_id,
                      preserve_existing_dependencies=bool(integration_override), integration_ref=integration_override)
    try:
        _prepare_selection_scope(store, project, config, args, task_id=targeted_task_id)
        coord, info = _build_coordinator(args, project, config, store, target)
    except _SetupError as exc:
        store.close()
        return exc.code
    chosen_provider = info["provider"]
    chosen_review_provider = info["review_provider"]
    independent_review_configured = info["independent_review_configured"]
    require_independent_review = info["require_independent_review"]
    integration_ref = info["integration_ref"]
    count = 0
    while True:
        try:
            progressed = coord.tick()
        except TargetSelectionError as exc:
            print(f"target selection error: {exc}", file=sys.stderr)
            store.close()
            return 2
        count += progressed
        if args.once or progressed == 0:
            break
    adverse_block = getattr(coord, "last_adverse_block", None)
    ownership_refusals = getattr(coord, "last_execution_refusals", [])
    ownership_refused = bool(ownership_refusals) and count == 0
    refusal_code, refusal_message = stage_dispatch_refusal(ownership_refusals)
    if args.json:
        print(
            json.dumps(
                {
                    "progressed": count,
                    "provider": chosen_provider,
                    "review_provider": chosen_review_provider,
                    "independent_review_configured": independent_review_configured,
                    "require_independent_review": require_independent_review,
                    "integration_ref": integration_ref,
                    "targeted_mode": targeted_mode,
                    "targeted_task_id": str(targeted_task_id) if targeted_task_id is not None else None,
                    **({"active_execution_refusals": ownership_refusals} if ownership_refusals else {}),
                    **(
                        {
                            "stop_reason": "BLOCKED",
                            "message": "adverse review gate refused integration: " + "; ".join(adverse_block),
                        }
                        if adverse_block
                        else {}
                    ),
                    **({"stop_reason": refusal_code, "message": refusal_message}
                       if ownership_refused else {}),
                },
                indent=2,
                sort_keys=True,
            )
        )
        store.close()
        return 2 if ownership_refused else (1 if adverse_block else 0)
    print(f"progressed: {count}")
    print(f"provider: {chosen_provider}")
    print(f"review_provider: {chosen_review_provider}")
    print(f"independent_review_configured: {independent_review_configured}")
    print(f"require_independent_review: {require_independent_review}")
    print(f"integration_ref: {integration_ref}")
    print(f"targeted_mode: {targeted_mode}")
    print(f"targeted_task_id: {targeted_task_id}")
    store.close()
    if ownership_refused:
        if refusal_code == "REFUSED:active_execution":
            print("continue refused: task has an existing live or unknown stage execution", file=sys.stderr)
        else:
            print("continue refused: " + refusal_message, file=sys.stderr)
        return 2
    if adverse_block:
        print("adverse review gate refused integration: " + "; ".join(adverse_block), file=sys.stderr)
        return 1
    return 0


def _current_branch_ref(project: Path) -> str | None:
    result = GitWorkspace(project).run("symbolic-ref", "-q", "HEAD", check=False)
    ref = result.stdout.strip()
    return ref if result.returncode == 0 and ref else None


def command_status(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    rows = store.tasks()
    control = queue_control_report(store)
    if args.json:
        report = health(store)
        print(
            json.dumps(
                {
                    "ok": report.ok,
                    "task_count": report.task_count,
                    "open_task_count": report.open_task_count,
                    "eligible_open_task_count": report.eligible_open_task_count,
                    "blocked_task_count": report.blocked_task_count,
                    "blocked_reason_buckets": report.blocked_reason_buckets,
                    "running_count": report.running_count,
                    "source_ready_count": report.source_ready_count,
                    "done_count": report.done_count,
                    "failed_execution_count": report.failed_execution_count,
                    "unknown_execution_count": report.unknown_execution_count,
                    "backlog_state": report.backlog_state,
                    "latest_implementation_failure": report.latest_implementation_failure,
                    "queue_control": control,
                    "provider_cooldowns": _json_safe_cooldowns(active_cooldowns(store, load_config(project).provider_failure_cooldown_seconds)),
                    "provider_operator_pauses": operator_pause_rows(
                        store,
                        (adapter.name for adapter in adapters_from_config(load_config(project))),
                    ),
                    **_health_scope_fields(report),
                    "tasks": [
                        {
                            "id": row["id"],
                            "stage": row["stage"],
                            "status": row["status"],
                            "title": row["title"],
                            "source": row["source"],
                            "source_id": row["source_id"],
                            **task_details(store, row["id"]),
                        }
                        for row in rows
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
        store.close()
        return 0
    if not rows:
        print("backlog: EMPTY")
    for line in format_queue_control(control):
        print(line)
    report = health(store)
    print(
        "counts: "
        f"tracked={report.task_count} "
        f"open={report.open_task_count} "
        f"eligible_open={report.eligible_open_task_count} "
        f"blocked={report.blocked_task_count} "
        f"running={report.running_count} "
        f"stale={report.stale_execution_count} "
        f"source_ready={report.source_ready_count} "
        f"unresolved_validation={report.unresolved_validation_count} "
        f"unresolved_process_trees={report.unresolved_process_tree_count}"
    )
    for reason, count in report.blocked_reason_buckets.items():
        print(f"blocked_bucket {reason}: {count}")
    for line in format_cooldowns(active_cooldowns(store, load_config(project).provider_failure_cooldown_seconds)):
        print(line)
    config = load_config(project)
    for line in format_operator_pauses(
        operator_pause_rows(store, (adapter.name for adapter in adapters_from_config(config)))
    ):
        print(line)
    for row in rows:
        print(f"{row['id']} {row['stage']} {row['status']} {row['title']}")
    store.close()
    return 0


def command_plan(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    payload_path = WorkspaceBoundary(project).require_inside(Path(args.file).resolve())
    raw_payload = payload_path.read_text(encoding="utf-8")
    planner = ObjectivePlanner()
    objective = planner.parse(raw_payload)
    payload = json.loads(raw_payload)
    store = Store(db_path(project))
    store.migrate()
    provenance = None
    if getattr(args, "resume_scope", None) or getattr(args, "source_objective", None):
        from .selection_scope import ScopeError, authorize_children
        try:
            if not getattr(args, "resume_scope", None) or not getattr(args, "source_objective", None):
                raise ScopeError("scoped objective planning requires --resume-scope and --source-objective")
            scope = _prepare_selection_scope(store, project, load_config(project), args)
            provenance = authorize_children(store, scope, args.source_objective, objective.tasks)
        except (ScopeError, _SetupError) as exc:
            store.close()
            if isinstance(exc, ScopeError):
                print(str(exc), file=sys.stderr)
            return 2
    store.save_objective(objective.id, objective.title, payload)
    planner.write_backlog(objective, payload, runtime_dir(project) / "backlog.json", selection_scope=provenance)
    sync_source(store, LocalBacklogSource(runtime_dir(project) / "backlog.json").discover())
    store.close()
    if args.json:
        print(
            json.dumps(
                {
                    "objective_id": objective.id,
                    "title": objective.title,
                    "task_count": len(objective.tasks),
                    "backlog": str((runtime_dir(project) / "backlog.json").resolve()),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"planned objective: {objective.id} ({len(objective.tasks)} tasks)")
    return 0


def _json_safe_cooldowns(cooldowns: list[dict[str, object]]) -> list[dict[str, object]]:
    return [dict(item) for item in cooldowns]


def command_cooldown(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    config = load_config(project)
    store = Store(db_path(project))
    store.migrate()
    try:
        if args.cooldown_command == "clear":
            cleared = clear_cooldown(
                store, args.provider or getattr(args, "provider_name", None), config.provider_failure_cooldown_seconds
            )
            if args.json:
                print(json.dumps({"cleared": cleared}, sort_keys=True))
            elif cleared:
                print(f"cleared provider cooldown: {', '.join(cleared)}; selection may use it again immediately")
            else:
                print("no provider is in cooldown")
            return 0
        active = active_cooldowns(store, config.provider_failure_cooldown_seconds)
        if args.json:
            print(json.dumps({"provider_cooldowns": _json_safe_cooldowns(active)}, indent=2, sort_keys=True))
        elif active:
            for line in format_cooldowns(active):
                print(line)
        else:
            print("no provider is in cooldown")
        return 0
    finally:
        store.close()


def command_provider(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    config = load_config(project)
    names = [adapter.name for adapter in adapters_from_config(config)]
    store = Store(db_path(project))
    store.migrate()
    try:
        if args.provider_command in {"pause", "resume"}:
            try:
                provider = set_provider_paused(
                    store,
                    args.provider_name,
                    names,
                    paused=args.provider_command == "pause",
                )
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            paused = args.provider_command == "pause"
            payload = {"provider": provider, "paused": paused}
            if args.json:
                print(json.dumps(payload, sort_keys=True))
            else:
                state = "paused by operator" if paused else "resumed for automatic selection"
                print(f"provider {provider}: {state}")
            return 0
        rows = operator_pause_rows(store, names)
        if args.json:
            print(json.dumps({"providers": rows}, indent=2, sort_keys=True))
        else:
            for row in rows:
                state = "paused by operator" if row["paused"] else "active"
                print(f"provider {row['provider']}: {state}")
        return 0
    finally:
        store.close()


def command_provider_models(args: argparse.Namespace) -> int:
    from .provider_models import SNAPSHOT_INSPECTED, inspect_model_snapshot

    status, model_ids = inspect_model_snapshot(Path(args.project), args.provider, getattr(sys.stdin, "buffer", None))
    print(json.dumps({"status": status, "model_ids": model_ids}, sort_keys=True))
    return 0 if status == SNAPSHOT_INSPECTED else 2


def command_provider_pin_model(args: argparse.Namespace) -> int:
    from .provider_model_pin import update_model_pin

    code, receipt = update_model_pin(Path(args.project), args.provider, args.stage, args.model, args.save)
    print(json.dumps(receipt, sort_keys=True))
    return code


def command_retry_task(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    config = load_config(project)
    store = Store(db_path(project))
    store.migrate()
    task = store.get_task(args.task)
    if task is None:
        print(f"task does not exist: {args.task}", file=sys.stderr)
        store.close()
        return 2
    if task["status"] != TaskStatus.BLOCKED:
        print(f"task is not blocked: {args.task} (status {task['status']})", file=sys.stderr)
        store.close()
        return 2
    try:
        _sync_all_sources(store, project, config, args.task)
    except Exception as exc:  # noqa: BLE001 - a stale eligibility snapshot must never authorize retry.
        print(
            f"retry refused: source eligibility could not be refreshed ({type(exc).__name__}); "
            f"task {args.task} remains blocked",
            file=sys.stderr,
        )
        store.close()
        return 2
    task = store.get_task(args.task)
    if task is None:
        print(f"task does not exist: {args.task}", file=sys.stderr)
        store.close()
        return 2
    from .objective_roots import objective_root_reason
    from .scheduling import _source_refusal_reason

    obj_reason = objective_root_reason(store, task)
    if obj_reason:
        print(
            f"retry refused: task {args.task} is an objective root ({obj_reason}); "
            "plan child tasks (stagemesh plan) instead of retrying directly",
            file=sys.stderr,
        )
        store.close()
        return 2
    source_reason = _source_refusal_reason(store, task)
    if source_reason:
        state = store.source_state(str(task["source"]), str(task["source_id"])) if task["source"] and task["source_id"] else {}
        detail = state.get("eligibility_reason")
        reason_msg = f"{source_reason} ({detail})" if detail and detail not in source_reason else source_reason
        print(
            f"retry refused: task {args.task} cannot be unblocked because {reason_msg}; "
            "resolve the source condition before retrying",
            file=sys.stderr,
        )
        store.close()
        return 2
    from .block_kinds import BlockKind, classify_block

    block = classify_block(store, args.task)
    candidate = store.latest_candidate(args.task)
    if (
        block is not None
        and block.kind is BlockKind.EXTERNAL_DEPENDENCY
        and block.failure_code == "external_evidence_required"
        and browser_evidence_required(block.reason, block.requirements)
        and candidate is not None
        and not browser_evidence_accepted(store, project, args.task, str(candidate["sha"]))
        and browser_review_requirement(store, project, args.task, str(candidate["sha"])) is None
    ):
        print(
            f"retry refused: task {args.task} still lacks verified browser evidence for candidate {candidate['sha']}; "
            "run `stagemesh evidence capture-browser --help` to capture it, then rerun the window for independent review",
            file=sys.stderr,
        )
        store.close()
        return 2
    resume_task(
        store,
        args.task,
        adverse_policy=config.adverse_review if config.require_independent_review else None,
    )
    task = store.get_task(args.task)
    from .audit import record_audit

    candidate = store.latest_candidate(args.task)
    retry_payload: dict[str, object] = {
        "task_id": args.task,
        "stage": str(task["stage"]),
    }
    if candidate is not None:
        retry_payload["candidate_sha"] = str(candidate["sha"])
    record_audit(store, "task.operator_retry_requested", retry_payload)
    if args.json:
        print(json.dumps({"task_id": args.task, "status": task["status"], "stage": task["stage"]}, sort_keys=True))
    else:
        print(f"task {args.task} unblocked: status {task['status']} stage {task['stage']}")
    store.close()
    return 0


def _health_scope_fields(report) -> dict[str, object]:
    return {
        "ok_scope": "current",
        "current_problems": list(report.current_problems),
        "historical_failed_execution_count": report.historical_failed_execution_count,
        "current_failed_execution_count": report.current_failed_execution_count,
        "stale_execution_count": report.stale_execution_count,
        "unresolved_validation_count": report.unresolved_validation_count,
        "unresolved_process_tree_count": report.unresolved_process_tree_count,
    }


def command_run_ready(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    requested = str(args.task).strip() if args.task is not None else None
    if requested is not None and not requested:
        print("target task id must not be empty", file=sys.stderr)
        return 2
    config = load_config(project)
    try:
        config, _ = _runtime_provider_selection(config, getattr(args, "providers", None))
    except ConfigValidationError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    store = Store(db_path(project))
    store.migrate()
    integration_override = getattr(args, "integration_ref", None)
    integration_ref = integration_override or config.integration_ref or _current_branch_ref(project)
    try:
        scope = _prepare_selection_scope(
            store, project, config, args, task_id=requested, integration_ref=integration_ref,
        )
        if scope is None:
            _sync_all_sources(store, project, config, requested,
                              preserve_existing_dependencies=bool(integration_override), integration_ref=integration_ref)
    except _SetupError as exc:
        store.close()
        return exc.code
    info: dict[str, object] = {}
    provider_notice_index = 0

    def live_provider_notice(message: str) -> None:
        if args.json:
            return
        notice = _live_provider_notice(message)
        if notice is None:
            return
        nonlocal provider_notice_index
        provider_notice_index = len(provider_log.lines)
        print(f"    {notice}", flush=True)

    provider_log = ProviderLog(echo=False, on_line=live_provider_notice)
    if not args.json:
        for line in format_cooldowns(active_cooldowns(store, config.provider_failure_cooldown_seconds)):
            print(line, flush=True)

    def make_coordinator(target: TargetSelection) -> Coordinator:
        coord, details = _build_coordinator(args, project, config, store, target, provider_log)
        info.update(details)
        return coord

    def on_step(step: dict[str, object]) -> None:
        if not args.json:
            nonlocal provider_notice_index
            notices = provider_log.lines[provider_notice_index:]
            provider_notice_index = len(provider_log.lines)
            print(format_step_update(step, notices=notices), flush=True)
            if getattr(args, "verbose", False):
                for notice in notices:
                    print(f"    trace: {notice.strip()}", flush=True)
            print(flush=True)

    compact_timeline = getattr(args, "command", None) == "continue" and not getattr(args, "verbose", False)

    def on_start(message: str) -> None:
        if not args.json:
            if compact_timeline and not (message.startswith(("StageMesh run", "task selection", "["))):
                return
            print(message, flush=True)

    exhausted_tasks: list[dict[str, object]] = []
    seen_exhausted: set[str] = set()
    blocked_tasks: list[RunSummary] = []
    held_for_retry: set[str] = set()  # blocked earlier in this run: retried automatically only after the other work is done
    try:
        while True:
            summary = run_ready(
                store, project, make_coordinator, task_id=requested, max_steps=getattr(args, "max_steps", 50), on_step=on_step, on_start=on_start,
                auto_plan=not getattr(args, "no_auto_plan", False),
                policy=_selection_policy(config, args),
                chooser=_interactive_chooser if getattr(args, "choose", False) else None,
                worktree_root_path=config.runtime.worktree_root if config.runtime else None,
                no_auto_retry=held_for_retry,
                planning_runtime_config=config if getattr(args, "providers", None) else None,
                planning_live_acceptance=getattr(args, "live_acceptance", None),
                retained_stage_only=getattr(args, "retained_stage_only", False),
            )
            if blocked_tasks and summary.stop_reason == "REFUSED:no_eligible_task":
                retryable = [item for item in blocked_tasks if can_auto_retry(store, str(item.task_id))]
                if retryable:  # all other work is done: give each ordinary provider/workspace block its bounded retry, then re-walk
                    for item in retryable:
                        blocked_tasks.remove(item)
                        held_for_retry.discard(str(item.task_id))
                        seen_exhausted.discard(str(item.task_id))
                    continue
                summary = blocked_tasks.pop()  # nothing else could run, so the task block is the real stop
            elif _continue_after_task_block(summary, requested) and str(summary.task_id) not in seen_exhausted:
                seen_exhausted.add(str(summary.task_id))
                held_for_retry.add(str(summary.task_id))
                blocked_tasks.append(summary)
                if not args.json:
                    print(f"task {summary.task_id}: blocked ({summary.message}); continuing with the next eligible task", flush=True)
                    print(flush=True)
                continue
            if exhausted_tasks:
                summary.detail.setdefault("continued_after_provider_exhaustion", list(exhausted_tasks))
            if blocked_tasks:
                summary.detail.setdefault(
                    "continued_after_task_block", [{"task_id": item.task_id, "reason": item.message} for item in blocked_tasks]
                )
            if not _continue_after_provider_exhaustion(summary, requested):
                break
            task = str(summary.task_id or "")
            if task in seen_exhausted:
                summary.message = (summary.message + "; " if summary.message else "") + "queue walk stopped because task selection repeated an exhausted task"
                break
            seen_exhausted.add(task)
            failure = summary.detail.get("failure", {}) if isinstance(summary.detail, dict) else {}
            exhausted_tasks.append(
                {
                    "task_id": task,
                    "reason": str(failure.get("reason") or summary.message),
                    "provider_sequence": list(failure.get("provider_sequence") or []),
                }
            )
            if not args.json:
                print(f"task {task}: implementation providers exhausted; continuing with the next eligible task", flush=True)
                print(flush=True)
    except _SetupError as exc:
        store.close()
        return exc.code
    if scope is not None:
        from .selection_scope import preview
        summary.detail["scope"] = preview(store, project, _selection_policy(config, args))
    store.close()
    info["provider_events"] = provider_log.lines
    return _report_run_ready(summary, info, as_json=args.json)


def _pr_window_resume_command(project: Path, task_id: str) -> str | None:
    from .window_journal import latest_task_context

    store = Store(db_path(project))
    store.migrate()
    try:
        context = latest_task_context(store, task_id)
    finally:
        store.close()
    if context is None or context.get("integration_mode") != "pr":
        return None
    command = context.get("resume_command")
    return command if isinstance(command, str) and command else None


def _continue_after_task_block(summary: RunSummary, requested: str | None) -> bool:
    """A blocked task keeps its evidence and stays blocked; it must not stop unrelated eligible work."""
    return requested is None and summary.stop_reason == "BLOCKED" and bool(summary.task_id)


def _continue_after_provider_exhaustion(summary: RunSummary, requested: str | None) -> bool:
    if requested is not None or summary.stop_reason != "NO_PROGRESS":
        return False
    failure = summary.detail.get("failure") if isinstance(summary.detail, dict) else None
    if not isinstance(failure, dict):
        return False
    if failure.get("event") not in {"task.implementation_unsuccessful", "task.capacity_failure"}:
        return False
    reason = str(failure.get("reason") or "")
    return failure.get("pool_exhausted") is True or reason.startswith("all_implementation_providers_")


def _live_provider_notice(message: str) -> str | None:
    line = message.strip()
    if line.startswith(("selected implementation provider ", "selected review provider ")):
        return line
    if line.startswith(("fallback:", "REFUSED:")):
        return line
    if line.startswith(("skipped ", "skipped review provider ")):
        return line
    if line.startswith("provider ") and " is at capacity -> using " in line:
        return line
    if line.startswith("every provider is at capacity;"):
        return line
    return None


QUEUE_RUN_REFUSAL = """\
queue-run refused: it is legacy/raw queue execution. It can start broad queue work, retry tasks and interrupt provider work
outside the production-safe workflow, so it no longer runs by default.

For production-safe unattended work use run-window, for example:
  stagemesh run-window --duration 45m --concurrency 2 --max-steps-per-task 8 --integration pr

To run the legacy behavior anyway, pass --legacy-unsafe explicitly:
  stagemesh queue-run --legacy-unsafe --concurrency N
Legacy queue-run does not sweep worktrees unless you also pass --sweep-worktrees."""

QUEUE_RESUME_WARNING = (
    "warning: queue-control resume only opens queue admission. It does not make legacy queue-run production-safe; "
    "use `stagemesh run-window` for production unattended work."
)


def command_queue_run(args: argparse.Namespace) -> int:
    _, label_error = _label_selector(args)
    if label_error:
        print(label_error, file=sys.stderr)
        return 2
    if not getattr(args, "legacy_unsafe", False):
        print(QUEUE_RUN_REFUSAL, file=sys.stderr)
        return 2
    if args.concurrency < 1:
        print("--concurrency must be at least 1", file=sys.stderr)
        return 2
    args.parallel = args.concurrency
    return command_run_parallel(args, queue=True)


def command_queue_control(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    reason = getattr(args, "reason", None) or f"operator requested queue {args.queue_control_command}"
    if args.queue_control_command == "pause":
        report = request_queue_control(store, "paused", reason)
    elif args.queue_control_command == "resume":
        report = request_queue_control(store, "resumed", reason)
    elif args.queue_control_command == "stop":
        report = request_queue_control(store, "stopping", reason, terminate_running=args.terminate_running)
    else:
        report = queue_control_report(store)
    store.close()
    if args.queue_control_command == "resume":
        print(QUEUE_RESUME_WARNING, file=sys.stderr)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    else:
        print(f"queue admission: {report['state']}")
        print(f"active executions: {len(report['active_executions'])}")
        if args.queue_control_command == "status":
            for line in format_queue_control(report)[1:]:
                print(line)
    return 0


def command_run_parallel(args: argparse.Namespace, *, queue: bool = False) -> int:
    project = Path(args.project).resolve()
    config = load_config(project)
    store = Store(db_path(project))
    store.migrate()
    if _refuse_paused_explicit_provider(args, store):
        store.close()
        return 2
    try:
        scope = _prepare_selection_scope(store, project, config, args)
        if scope is None:
            _sync_all_sources(store, project, config, None)
    except _SetupError as exc:
        store.close()
        return exc.code
    gate: dict[str, object] | None = None
    if queue:
        from .queue_run import preflight

        gate = preflight(project, config, require_ref=not getattr(args, "dry_run", False))
        if not gate["ok"]:
            store.close()
            return _report_queue_refusal(gate, as_json=args.json)
    limiter = ProviderLimiter(
        config.parallel.provider_max_concurrency,
        {name: spec.max_concurrency for name, spec in config.provider_specs.items() if spec.max_concurrency is not None},
    )
    wiring = ParallelWiring(limiter, IntegrationLock(runtime_dir(project) / "integration.lock"))
    print_lock = threading.Lock()
    info: dict[str, object] = {}

    def emit(task_id: str, text: str) -> None:
        if args.json:
            return
        prefix = f"[{task_id}] " if task_id != "run" else "[run] "
        with print_lock:  # whole blocks at a time, so one task's lines never interleave with another's
            print("\n".join(prefix + line if line.strip() else prefix.rstrip() for line in text.splitlines()), flush=True)

    runner: ParallelRunner

    def live_provider_notice(task_id: str, message: str) -> None:
        notice = _live_provider_notice(message)
        if notice is not None:
            emit(task_id, notice)

    def task_provider_log(task_id: str) -> ProviderLog:
        log = runner.provider_log(task_id)
        log.set_on_line(lambda message, task_id=task_id: live_provider_notice(task_id, message))
        return log

    queue_live_acceptance = _live_acceptance_mode(args, queue=queue)

    def make_coordinator(target: TargetSelection, task_store: Store, task_id: str) -> Coordinator:
        if scope is not None:
            from .selection_scope import attach
            attach(task_store, project, config, scope)
        try:
            coord, details = _build_coordinator(
                args,
                project,
                config,
                task_store,
                target,
                task_provider_log(task_id),
                parallel=wiring,
                **_live_acceptance_build_kwargs(queue_live_acceptance),
            )
        except _SetupError as exc:
            raise SetupRefused(f"provider setup failed for task {task_id} (see stderr; exit {exc.code})") from exc
        info.update(details)
        return coord

    runner_class = QueueRunner if queue else ParallelRunner
    runner = runner_class(
        store,
        project,
        make_coordinator,
        concurrency=args.parallel,
        policy=_selection_policy(config, args),
        auto_plan=not getattr(args, "no_auto_plan", False),
        max_steps=getattr(args, "max_steps", 50),
        limiter=limiter,
        emit=emit,
        wait_for_providers=queue and not getattr(args, "no_wait_for_providers", False),
        sweep_worktrees=not queue or getattr(args, "sweep_worktrees", False),
        **(
            {"focus": getattr(args, "focus", None), "sprint": getattr(args, "sprint", None)}
            if queue
            else {}
        ),
    )
    selector, _ = _label_selector(args)
    if selector:
        runner.summary.focus = {**(runner.summary.focus or {}), "label": selector}
    wiring.on_integration_event = lambda task_id, event, detail: runner.note(task_id, event, **detail)
    emit(
        "run",
        "\n".join(
            [
                (
                    f"StageMesh {'queue-run' if queue else 'continue'}: up to {args.parallel} "
                    "tasks in parallel, one worktree per task"
                ),
                f"project checkout: {project}",
                f"worktree root: {config.runtime.worktree_root if config.runtime else worktree_root(project)}",
                *(
                    [
                        "active focus: "
                        + ", ".join(f"{key}={value!r}" for key, value in runner.summary.focus.items())
                    ]
                    if runner.summary.focus
                    else []
                ),
                *format_cooldowns(active_cooldowns(store, config.provider_failure_cooldown_seconds)),
            ]
        ),
    )
    summary = runner.run()
    if scope is not None:
        from .selection_scope import preview
        summary.focus = {**(summary.focus or {}), **preview(store, project, _selection_policy(config, args))}
    store.close()
    return _report_parallel(summary, info, as_json=args.json, preflight=gate)


def _report_queue_refusal(gate: dict[str, object], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"mode": "queue", "stop_reason": "REFUSED:preflight_failed", "succeeded": False, "preflight": gate, "tasks": []}, indent=2, sort_keys=True))
    else:
        print("queue-run refused: project preflight failed", file=sys.stderr)
        smoke = gate["smoke"]  # type: ignore[index]
        for check in smoke.get("checks", []):  # type: ignore[union-attr]
            if check["status"] == "fail":
                print(f"  [FAIL] {check['name']}: {check['detail']}", file=sys.stderr)
                for item in check.get("items", []):
                    print(f"         - {item}", file=sys.stderr)
        if smoke.get("detail") and not smoke.get("ok"):  # type: ignore[union-attr]
            print(f"  {smoke['detail']}", file=sys.stderr)  # type: ignore[index]
        for check in gate["checks"]:  # type: ignore[union-attr]
            if not check["ok"]:
                print(f"  [FAIL] {check['name']}: {check.get('detail', '')}", file=sys.stderr)
    return 2


def _report_parallel(summary: ParallelSummary, info: dict[str, object], *, as_json: bool, preflight: dict[str, object] | None = None) -> int:
    if as_json:
        extra: dict[str, object] = {}
        if preflight is not None:
            refused = [t.task_id for t in summary.tasks if t.summary and t.summary.stop_reason.startswith("REFUSED:")]
            extra = {"mode": "queue", "preflight": preflight, "refused": refused}
        print(json.dumps({**summary.to_dict(), **extra, "provider_config": info}, indent=2, sort_keys=True, default=str))
    else:
        if summary.focus is not None:
            print("Queue focus: " + ", ".join(f"{key}={value!r}" for key, value in summary.focus.items()))
            if summary.skipped_out_of_focus:
                shown = ", ".join(f"{item['task_id']} ({item['reason']})" for item in summary.skipped_out_of_focus[:10])
                print(f"Skipped out of focus: {shown}")
        for task in summary.tasks:
            outcome = task.summary.stop_reason if task.summary else "UNSET"
            print(f"[{task.task_id}] result: {outcome}" + (f" - {task.summary.message}" if task.summary and task.summary.message else ""))
            shown = task.summary.detail.get("diagnosis") if task.summary else None
            if shown:
                print(f"[{task.task_id}]   diagnosis: {shown['category']} at {shown['stage']}: {shown['summary']}")
                print(f"[{task.task_id}]   next step: {shown['recommendation']}")
                for line in format_excerpt(shown):
                    print(f"[{task.task_id}] {line}")
                for line in format_findings(shown.get("review_findings", [])):
                    print(f"[{task.task_id}] {line}")
        print(f"Parallel run stopped: {summary.stop_reason.replace('_', ' ').lower()}" + (f" ({summary.message})" if summary.message else ""))
    if summary.interrupted:
        return 130
    if summary.succeeded:
        return 0
    return 2 if summary.stop_reason.startswith("REFUSED:") else 1


def _interactive_chooser(candidates) -> str | None:
    """Prompt on the terminal; returns None (a refusal) when stdin is not interactive or the answer is not a listed number."""
    if not sys.stdin or not sys.stdin.isatty():
        print("--choose needs an interactive terminal", file=sys.stderr)
        return None
    for number, candidate in enumerate(candidates, start=1):
        print(f"  {number}. task {candidate.task_id}: {candidate.title[:80]} [{candidate.describe()}]", file=sys.stderr)
    answer = input("Run which task? ").strip()
    return candidates[int(answer) - 1].task_id if answer.isdigit() and 1 <= int(answer) <= len(candidates) else None


def _format_recovered(item: object) -> str:
    """One line per recovery entry. Entries are not all stale executions: automatic recoveries (rebaseline, rebind, revalidate,
    re-integrate) carry task/candidate keys and no execution id, and a detached built-in stage has no pid. Never raises."""
    if not isinstance(item, dict):
        return f"recovered: {item}"
    task = item.get("task_id")
    where = f" (task {task})" if task is not None else ""
    if item.get("execution_id") is not None:
        pid = item.get("pid")
        state = f"pid {pid} dead" if pid is not None else str(item.get("process_state") or item.get("reason") or "no process")
        return f"recovered stale execution {item['execution_id']} ({state}){where}"
    if item.get("auto_recovery"):
        sha = str(item.get("candidate_sha") or "")[:10]
        note = f": {item['message']}" if item.get("message") else ""
        return f"automatic recovery {item['auto_recovery']}{where}" + (f" candidate {sha}" if sha else "") + note
    detail = item.get("action") or item.get("reason") or ", ".join(sorted(str(key) for key in item)) or "no details"
    return f"recovered{where}: {detail}"


def _report_run_ready(summary: RunSummary, info: dict[str, object], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({**summary.to_dict(), "providers": info}, indent=2, sort_keys=True))
    else:
        for item in summary.recovered:
            print(_format_recovered(item))
        print(format_stop(summary))
    if summary.succeeded:
        return 0
    return 2 if summary.stop_reason.startswith("REFUSED:") else 1


def command_project_smoke(args: argparse.Namespace) -> int:
    """Generic compatibility smoke: profile, generated contracts, gate safety, forbidden patterns, selection (no implementation)."""
    from .profile_smoke import run_smoke

    project = Path(args.project).resolve()
    config = load_config(project)
    report = run_smoke(
        project,
        config,
        task_ids=args.task,
        dry_run_selection=args.dry_run_selection,
        sync=lambda store, targeted: _sync_all_sources(store, project, config, targeted),
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return 0 if report.ok else 1
    marks = {"pass": "PASS", "fail": "FAIL", "warn": "WARN", "skip": "SKIP"}
    print(f"StageMesh project smoke: {project}" + (f" (profile {report.profile})" if report.profile else ""))
    for check in report.checks:
        print(f"  [{marks[check.status]}] {check.name}: {check.detail}")
        for item in check.items:
            print(f"         - {item}")
    for probe in report.probes:
        print(f"  probe {probe['title']!r}: expected {probe['expected']}, selected {probe['selected']} ({'ok' if probe['ok'] else 'MISMATCH'})")
    for task in report.tasks:
        if "task_type" in task:
            print(f"  task {task['task_id']}: type {task['task_type']} ({task['selection']['source']}); gates {', '.join(task['gates'])}")
    if report.selection:
        nxt = report.selection["next"]
        print("  next task: " + (f"{nxt['task_id']} - {nxt['reason']}" if "task_id" in nxt else str(nxt.get("message"))))
    print("Smoke " + ("passed" if report.ok else "FAILED"))
    return 0 if report.ok else 1


def command_profile(args: argparse.Namespace) -> int:
    """Validate the project profile; with --task, show the task type, contract scope and gates it would generate (no writes)."""
    from .auto_plan import AutoPlanError, profile_payload, validate_generated
    from .profile import ProfileError, expand_gate, load_profile

    project = Path(args.project).resolve()
    try:
        profile = load_profile(project)
    except ProfileError as exc:
        print(f"profile invalid: {exc}", file=sys.stderr)
        return 2
    if profile is None:
        print("no project profile (.stagemesh/profile.json); auto-planning falls back to root-level gate detection", file=sys.stderr)
        return 1
    report: dict[str, object] = {
        "name": profile.name,
        "contract_generation": profile.contract_generation,
        "task_types": {
            t.id: {"level": t.level, "gates": [expand_gate(profile, g)["name"] for g in t.gates], "allowed_files": list(t.allowed_files)}
            for t in profile.types.values()
        },
        "forbidden_files": list(profile.forbidden_files),
        "default_type": profile.default_type,
        "escalation_type": profile.escalation_type,
    }
    if args.task:
        import tempfile

        scratch = tempfile.TemporaryDirectory(prefix="stagemesh-profile-")
        store = Store(db_path(project))
        store.migrate()
        try:
            if store.get_task(args.task) is None:  # not synced yet: sync into a throwaway store so this stays read-only
                store.close()
                store = Store(Path(scratch.name) / "scratch.sqlite3")
                store.migrate()
                _sync_all_sources(store, project, load_config(project), args.task)
            planned = profile_payload(store, project, args.task)
            payload, info = planned  # type: ignore[misc]
            selection = info["selection"]
            validate_generated(payload)
        except (AutoPlanError, TypeError) as exc:
            print(f"cannot plan task {args.task}: {getattr(exc, 'message', exc)}", file=sys.stderr)
            store.close()
            scratch.cleanup()
            return 2
        store.close()
        scratch.cleanup()
        report["task"] = {
            "task_id": args.task,
            "selection": selection,
            "allowed_files": payload["allowed_files"],
            "forbidden_files": payload["forbidden_files"],
            "gates": [g["name"] for g in payload["required_tests"]],
            "max_changed_files": payload["max_changed_files"],
            "max_diff_lines": payload["max_diff_lines"],
            "validation_classification": payload["validation_classification"],
        }
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"profile {profile.name}: {len(profile.types)} task types")
        for type_id, info in report["task_types"].items():  # type: ignore[union-attr]
            print(f"  {type_id} ({info['level']}): {', '.join(info['gates'])}")
        if "task" in report:
            task = report["task"]  # type: ignore[assignment]
            print(f"task {task['task_id']}: type {task['selection']['type']} via {task['selection']['source']} "  # type: ignore[index]
                  f"({'; '.join(task['selection']['evidence'])}) -> gates {', '.join(task['gates'])}")  # type: ignore[index]
    return 0


def command_validation_bootstrap(args: argparse.Namespace) -> int:
    """Run a fixed Python unittest discovery gate and refuse a zero-test success."""
    import unittest

    project = Path(args.project).resolve()
    tests = project / "tests"
    if not tests.is_dir():
        print(
            "validation bootstrap failed: add at least one unittest-compatible test under tests/; "
            "the first implementation cannot complete with zero tests",
            file=sys.stderr,
        )
        return 2
    project_path = str(project)
    inserted = project_path not in sys.path
    if inserted:
        sys.path.insert(0, project_path)
    try:
        suite = unittest.TestLoader().discover(str(tests), pattern="test*.py")
    except (ImportError, OSError, ValueError) as exc:
        print(f"validation bootstrap failed: test discovery could not start ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 2
    finally:
        if inserted:
            sys.path.remove(project_path)
    count = suite.countTestCases()
    if count < 1:
        print(
            "validation bootstrap failed: no unittest-compatible tests were discovered under tests/; "
            "add a TestCase before completing this implementation",
            file=sys.stderr,
        )
        return 2
    print(f"validation bootstrap: running {count} discovered test(s)")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def command_recover_stale(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    try:
        if args.release_unknown:
            if not args.execution:
                raise OperatorActionError("--release-unknown needs --execution <id>: it releases one named execution, never a sweep")
            actions = [release_unknown_execution(store, args.task, args.execution, args.reason or "")]
        elif args.execution or args.reason:
            raise OperatorActionError("--execution and --reason only apply together with --release-unknown")
        else:
            actions = recover_stale(store, args.task)
    except OperatorActionError as exc:
        print(str(exc), file=sys.stderr)
        store.close()
        return 2
    task = store.get_task(args.task)
    payload = {
        "task_id": args.task,
        "stage": task["stage"],
        "status": task["status"],
        "actions": [action.to_dict() for action in actions],
        "released": sum(1 for action in actions if action.action == "RELEASED"),
    }
    store.close()
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for action in actions:
            print(f"{action.execution_id} pid={action.pid} {action.process_state} -> {action.action}")
        print(f"released: {payload['released']} task {args.task} {payload['stage']} {payload['status']}")
    return 0


def command_recover_implementation_identity(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    try:
        adapters = adapters_from_config(load_config(project))
        report = recover_implementation_identity(store, args.task, args.candidate, args.execution, args.reason or "", adapters)
    except (OperatorActionError, StoreValidationError, ConfigValidationError, ProviderValidationError) as exc:
        print(f"recover-implementation-identity rejected: {exc}", file=sys.stderr)
        store.close()
        return 2
    store.close()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        state = "recovered" if report["recovered"] else "already recorded"
        print(f"implementation identity {state} for {report['candidate_sha']} (task {args.task}, provider {report['provider']})")
    return 0


def command_adopt_candidate(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    try:
        report = adopt_candidate(store, project, args.task, args.sha, args.producer, validate=args.validate)
    except (OperatorActionError, StoreValidationError) as exc:
        print(f"adopt-candidate rejected: {exc}", file=sys.stderr)
        store.close()
        return 2
    store.close()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"adopted {report['candidate_sha']} for task {args.task}: {report['stage']} {report['status']}")
        if report["validation"]:
            print(f"validation: {report['validation']}")
    return 0


def command_health(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    report = health(store)
    control = queue_control_report(store)
    if args.json:
        print(
            json.dumps(
                {
                    "ok": report.ok,
                    "task_count": report.task_count,
                    "open_task_count": report.open_task_count,
                    "eligible_open_task_count": report.eligible_open_task_count,
                    "blocked_task_count": report.blocked_task_count,
                    "blocked_reason_buckets": report.blocked_reason_buckets,
                    "running_count": report.running_count,
                    "source_ready_count": report.source_ready_count,
                    "done_count": report.done_count,
                    "failed_execution_count": report.failed_execution_count,
                    "unknown_execution_count": report.unknown_execution_count,
                    "backlog_state": report.backlog_state,
                    "latest_implementation_failure": report.latest_implementation_failure,
                    "queue_control": control,
                    **_health_scope_fields(report),
                },
                indent=2,
                sort_keys=True,
            )
        )
        store.close()
        return 0
    print(f"ok: {report.ok} (current state only)")
    if report.current_problems:
        print(f"current_problems: {', '.join(report.current_problems)}")
    print(f"tasks: {report.task_count}")
    print(f"open_tasks: {report.open_task_count}")
    print(f"eligible_open_tasks: {report.eligible_open_task_count}")
    print(f"blocked_tasks: {report.blocked_task_count}")
    for reason, count in report.blocked_reason_buckets.items():
        print(f"blocked_bucket {reason}: {count}")
    print(f"running: {report.running_count}")
    print(f"source_ready_tasks: {report.source_ready_count}")
    print(f"done: {report.done_count}")
    print(f"failed_executions_historical: {report.historical_failed_execution_count}")
    print(f"failed_executions_current: {report.current_failed_execution_count}")
    print(f"stale_running_executions: {report.stale_execution_count}")
    print(f"unresolved_validation_trees: {report.unresolved_validation_count}")
    print(f"unresolved_process_trees: {report.unresolved_process_tree_count}")
    print(f"unknown_executions: {report.unknown_execution_count}")
    print(f"queue_admission: {control['state']}")
    print(f"queue_active_executions: {len(control['active_executions'])}")
    for line in format_queue_control(control)[1:]:
        print(line.strip())
    if report.latest_implementation_failure:
        print(f"latest_implementation_failure: {report.latest_implementation_failure.get('reason')}")
    print(f"backlog: {report.backlog_state}")
    store.close()
    return 0


def command_worker(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    capabilities = set(args.capability or ["code"])
    register_worker(store, args.worker_id, args.provider, capabilities, current_process_identity(), args.lease_seconds)
    heartbeat_worker(store, args.worker_id, args.lease_seconds)
    store.close()
    if args.json:
        print(
            json.dumps(
                {
                    "worker_id": args.worker_id,
                    "provider": args.provider,
                    "capabilities": sorted(capabilities),
                    "lease_seconds": args.lease_seconds,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"worker: {args.worker_id}")
    return 0


def command_operator(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    report = operator_report(store)
    if args.json:
        print(
            json.dumps(
                {
                    "summary": report.summary,
                    "lines": list(report.lines),
                    "sections": [
                        {"name": section.name, "rows": [dict(row) for row in section.rows]}
                        for section in report.sections
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
        store.close()
        return 0
    print(f"summary: {report.summary}")
    for line in report.lines:
        print(line)
    store.close()
    return 0


def _operator_project_id(project: Path) -> str:
    return "project-" + uuid.uuid5(uuid.NAMESPACE_URL, project.as_uri()).hex[:20]


def _operator_control(project: Path, enabled: bool):
    if not enabled:
        return None
    from .operator_control import OperatorControl

    secret = uuid.uuid4().hex + uuid.uuid4().hex
    return OperatorControl(_operator_project_id(project), secret, project=project)


def command_serve(args: argparse.Namespace) -> int:
    from .api_server import make_server
    from .operator_doctor import ProjectDoctor
    from .operator_providers import ProviderStatusProjection

    project = Path(args.project).resolve()
    ui_dir = Path(__file__).parent / "ui"
    control = _operator_control(project, bool(getattr(args, "enable_control", False)))
    server, api = make_server(
        db_path(project),
        port=args.port,
        static_dir=ui_dir if ui_dir.is_dir() else None,
        control=control,
        doctor=ProjectDoctor(project),
        provider_status=ProviderStatusProjection(project),
    )
    port = server.server_address[1]
    # The token rides in the URL fragment: browsers never send it to the server or write it to logs.
    url = f"http://127.0.0.1:{port}/#token={api.token}"
    if args.json:
        print(json.dumps({"url": url, "port": port, "token": api.token}), flush=True)
    else:
        mode = "control enabled" if control is not None else "read-only"
        print(f"StageMesh operator API on http://127.0.0.1:{port}/ ({mode}, loopback only)", flush=True)
        print(f"Open: {url}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def command_ui(args: argparse.Namespace) -> int:
    from .api_server import make_server
    from .operator_doctor import ProjectDoctor
    from .operator_projects import ProjectProjection, ProjectTarget
    from .operator_providers import ProviderStatusProjection
    from .ui_launcher import UiLaunchError, launch_ui

    project = Path(args.project).resolve()
    ui_dir = Path(__file__).parent / "ui"
    if not 0 <= args.port <= 65535:
        print("ui error: port must be between 0 and 65535", file=sys.stderr)
        return 2
    enable_control = bool(getattr(args, "enable_control", False))
    registry_path = getattr(args, "registry", None)
    servers: list[tuple[object, object, Path]] = []
    current_index = 0
    if registry_path:
        registrations = GlobalRegistry(Path(registry_path).resolve()).load()
        matches = [index for index, item in enumerate(registrations) if item.path == project]
        if len(matches) != 1:
            raise RegistryValidationError(
                "ui registry must contain the exact current project once; no default was inferred"
            )
        current_registration = registrations[matches[0]]
        if current_registration.db_path != db_path(project).resolve():
            raise RegistryValidationError("ui registry database does not match the current project store")
        for item in registrations:
            if not item.db_path.is_file():
                raise RegistryValidationError("every ui registry project must have an existing store")
        ordered = [current_registration] + [item for item in registrations if item.path != project]
        try:
            for index, item in enumerate(ordered):
                control = _operator_control(item.path, enable_control)
                server, api = make_server(
                    item.db_path,
                    port=args.port if index == 0 else 0,
                    static_dir=ui_dir if ui_dir.is_dir() else None,
                    control=control,
                    doctor=ProjectDoctor(item.path),
                    provider_status=ProviderStatusProjection(item.path),
                )
                servers.append((server, api, item.path))
        except Exception:
            for created_server, _created_api, _created_path in servers:
                created_server.server_close()
            raise
        targets = tuple(
            ProjectTarget(
                ordered[index].name,
                _operator_project_id(item_path),
                f"http://127.0.0.1:{server.server_address[1]}/",
                api.launch_tickets.issue,
            )
            for index, (server, api, item_path) in enumerate(servers)
        )
        for _server, api, item_path in servers:
            api.projects = ProjectProjection(_operator_project_id(item_path), targets)
        for other_server, _other_api, _other_path in servers[1:]:
            threading.Thread(target=other_server.serve_forever, daemon=True).start()
    else:
        control = _operator_control(project, enable_control)
        server, api = make_server(
            db_path(project),
            port=args.port,
            static_dir=ui_dir if ui_dir.is_dir() else None,
            control=control,
            doctor=ProjectDoctor(project),
            provider_status=ProviderStatusProjection(project),
        )
        servers.append((server, api, project))
    server, api, _current_path = servers[current_index]
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}/"
    launch_url = f"{base_url}#token={api.token}"
    try:
        launched = launch_ui(launch_url)
    except UiLaunchError as exc:
        for other_server, _other_api, _other_path in servers[1:]:
            other_server.shutdown()
        for created_server, _created_api, _created_path in servers:
            created_server.server_close()
        print(f"ui error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(
            json.dumps(
                {"url": base_url, "port": port, "launch_method": launched.method, "application": launched.application},
                indent=2,
                sort_keys=True,
            ),
            flush=True,
        )
    else:
        mode = "control enabled" if enable_control else "read-only"
        print(f"StageMesh UI opened at {base_url} ({launched.method}, {mode}); press Ctrl+C to stop", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for other_server, _other_api, _other_path in servers[1:]:
            other_server.shutdown()
        for created_server, _created_api, _created_path in servers:
            created_server.server_close()
    return 0


def command_dashboard(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    output = WorkspaceBoundary(project).require_inside(Path(args.output).resolve())
    output.parent.mkdir(parents=True, exist_ok=True)
    html = render_dashboard(store)
    output.write_text(html, encoding="utf-8")
    summary = dashboard_summary(store)
    report = operator_report(store)
    sections = ["Status Summary"] + [section.name for section in report.sections]
    active_executions = [
        dict(row)
        for section in report.sections
        if section.name == "Active Executions"
        for row in section.rows
    ]
    store.close()
    if args.json:
        print(
            json.dumps(
                {
                    "output": str(output),
                    "bytes": output.stat().st_size,
                    "summary": summary,
                    "sections": sections,
                    "active_executions": active_executions,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"dashboard: {output}")
    return 0


def command_demo(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    demo = create_demo_project(project, Path(args.output).resolve())
    if args.json:
        print(
            json.dumps(
                {
                    "root": str(demo.root),
                    "objective": str(demo.objective),
                    "readme": str(demo.readme),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"demo: {demo.root}")
    print(f"objective: {demo.objective}")
    print(f"readme: {demo.readme}")
    return 0


def command_release(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    artifact = build_release_artifact(project, Path(args.output).resolve(), __version__, args.candidate_sha)
    if args.json:
        manifest_data = json.loads(artifact.manifest.read_text(encoding="utf-8"))
        print(
            json.dumps(
                {
                    "archive": str(artifact.archive),
                    "manifest": str(artifact.manifest),
                    "checksums": str(artifact.checksums),
                    "version": manifest_data["version"],
                    "candidate_sha": manifest_data["candidate_sha"],
                    "file_count": manifest_data["file_count"],
                    "archive_size": artifact.archive.stat().st_size,
                    "checksums_size": artifact.checksums.stat().st_size,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"archive: {artifact.archive}")
    print(f"manifest: {artifact.manifest}")
    print(f"checksums: {artifact.checksums}")
    return 0


def command_work(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    queue = WorkQueue(store)
    if args.work_command == "enqueue":
        packet_id = queue.enqueue(args.task_id, args.stage, args.worker_id, args.candidate_sha)
        if args.json:
            print(json.dumps({"packet_id": packet_id}, indent=2, sort_keys=True))
            store.close()
            return 0
        print(f"packet: {packet_id}")
    elif args.work_command == "poll":
        packets = queue.poll(args.worker_id, args.limit, args.lease_seconds)
        if args.json:
            print(
                json.dumps(
                    {
                        "packets": [
                            {
                                "id": packet.id,
                                "task_id": packet.task_id,
                                "stage": packet.stage,
                                "candidate_sha": packet.candidate_sha,
                                "payload": packet.payload,
                            }
                            for packet in packets
                        ],
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            store.close()
            return 0
        for packet in packets:
            print(f"{packet.id} {packet.task_id} {packet.stage} {packet.candidate_sha or ''}")
    elif args.work_command == "list":
        packets = queue.list()
        if args.json:
            print(
                json.dumps(
                    {
                        "packets": [
                            {
                                "id": packet.id,
                                "task_id": packet.task_id,
                                "stage": packet.stage,
                                "worker_id": packet.worker_id,
                                "candidate_sha": packet.candidate_sha,
                                "status": packet.status,
                                "payload": packet.payload,
                                "created_at": packet.created_at,
                                "updated_at": packet.updated_at,
                            }
                            for packet in packets
                        ],
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            store.close()
            return 0
        if not packets:
            print("work: EMPTY")
        for packet in packets:
            print(f"{packet.id} {packet.task_id} {packet.stage} {packet.status} {packet.worker_id or ''} {packet.candidate_sha or ''}")
    elif args.work_command == "renew":
        renewed = queue.renew(args.packet_id, args.worker_id)
        if args.json:
            print(json.dumps({"packet_id": args.packet_id, "renewed": renewed}, indent=2, sort_keys=True))
            store.close()
            return 0
        print(f"renewed: {renewed}")
    elif args.work_command == "ack":
        queue.ack(args.packet_id, args.status)
        if args.json:
            print(json.dumps({"packet_id": args.packet_id, "status": args.status.upper()}, indent=2, sort_keys=True))
            store.close()
            return 0
        print(f"ack: {args.packet_id}")
    elif args.work_command == "export":
        output = WorkspaceBoundary(project).require_inside(Path(args.output).resolve())
        packet = queue.export(args.packet_id)
        write_packet_envelope(packet, output)
        if args.json:
            print(json.dumps({"packet_id": args.packet_id, "output": str(output)}, indent=2, sort_keys=True))
            store.close()
            return 0
        print(f"work-packet: {output}")
    elif args.work_command == "ack-file":
        output = WorkspaceBoundary(project).require_inside(Path(args.output).resolve())
        write_ack_envelope(args.packet_id, args.status, output)
        if args.json:
            print(
                json.dumps(
                    {"packet_id": args.packet_id, "status": args.status.upper(), "output": str(output)},
                    indent=2,
                    sort_keys=True,
                )
            )
            store.close()
            return 0
        print(f"work-ack: {output}")
    elif args.work_command == "import-ack":
        ack_path = WorkspaceBoundary(project).require_inside(Path(args.file).resolve())
        ack = import_ack(queue, ack_path)
        if args.json:
            print(json.dumps({"packet_id": ack.packet_id, "status": ack.status}, indent=2, sort_keys=True))
            store.close()
            return 0
        print(f"imported-ack: {ack.packet_id}")
    store.close()
    return 0


def command_report(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    report = render_final_report(project, store)
    output_path: Path | None = None
    if args.output:
        output_path = WorkspaceBoundary(project).require_inside(Path(args.output).resolve())
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(report, encoding="utf-8")
    if args.json:
        print(
            json.dumps(
                {
                    "candidate_sha": candidate_sha(project),
                    "output": str(output_path) if output_path else None,
                    "bytes": len(report.encode("utf-8")),
                    "runtime_task_count": len(store.tasks()),
                    "registered_worker_count": len(store.workers()),
                    "external_evidence_records_for_candidate": sum(
                        1
                        for row in store.external_evidence()
                        if row["candidate_sha"] == candidate_sha(project) and row["status"] == "PASS"
                    ),
                },
                indent=2,
                sort_keys=True,
            )
        )
    elif output_path:
        print(f"report: {output_path}")
    else:
        print(report)
    store.close()
    return 0


def command_acceptance_report(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    output = WorkspaceBoundary(project).require_inside(Path(args.output).resolve())
    data = local_acceptance_report(project, include_acceptance=not args.skip_acceptance)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
        return 0
    print(f"acceptance-report: {output}")
    return 0


def command_acceptance_matrix(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    output = WorkspaceBoundary(project).require_inside(Path(args.output).resolve())
    store = Store(db_path(project))
    store.migrate()
    data = acceptance_matrix(store, candidate_sha(project), root=project)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    store.close()
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
        return 0
    print(f"acceptance-matrix: {output}")
    return 0


def command_end_to_end_acceptance(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    output = WorkspaceBoundary(project).require_inside(Path(args.output).resolve())
    data = project_development_journey(project, candidate_sha(project))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
        return 0 if data["status"] == "COMPLETE" else 1
    print(f"end-to-end-acceptance: {output}")
    return 0 if data["status"] == "COMPLETE" else 1


def command_registry(args: argparse.Namespace) -> int:
    registry = GlobalRegistry(Path(args.registry).resolve())
    projects = registry.load()
    if args.json:
        print(
            json.dumps(
                {
                    "projects": [
                        {"name": project.name, "path": str(project.path), "db_path": str(project.db_path)}
                        for project in projects
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    for project in projects:
        print(f"{project.name} {project.path} {project.db_path}")
    return 0


def command_capacity(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    config = load_config(project)
    adapters = adapters_from_config(config)
    if args.primary_down or args.secondary_down:
        primary = args.primary if isinstance(args.primary, str) else ""
        secondary = args.secondary if isinstance(args.secondary, str) else ""
        if not primary.strip() or not secondary.strip():
            print(
                "capacity error: legacy fallback requires --primary and --secondary",
                file=sys.stderr,
            )
            return 2
        registry = CapacityRegistry()
        primary_kind = CapacityKind.CAPACITY if args.primary_down else CapacityKind.AVAILABLE
        secondary_kind = CapacityKind.CAPACITY if args.secondary_down else CapacityKind.AVAILABLE
        registry.record(primary, primary_kind)
        registry.record(secondary, secondary_kind)
        chosen = registry.choose_primary_secondary(primary, secondary)
        payload = {
            "chosen": chosen,
            "providers": registry.snapshot((primary, secondary)),
        }
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        print(
            f"chosen: {chosen or 'NONE'} "
            f"(legacy --primary/--secondary fallback check only; run `stagemesh capacity` without those flags for the active routing policy)"
        )
        return 0
    adapter_by_name = {adapter.name: adapter for adapter in adapters}
    priorities = {name: spec.priority for name, spec in config.provider_specs.items() if spec.priority is not None}
    pools = configured_stage_pools(config, adapters, priorities=priorities)
    store = Store(db_path(project))
    store.migrate()
    implementer = None
    if args.task:
        candidate = store.latest_candidate(args.task)
        implementer = str(candidate["produced_by"]) if candidate is not None and candidate["produced_by"] is not None else None
    pool = ProviderPool(
        adapters,
        pools,
        project=config.project,
        require_independent=config.require_independent_review,
        cooldown_seconds=config.provider_failure_cooldown_seconds,
        policy=config.provider_selection_policy,
        weights=config.provider_weights,
        priorities=priorities,
        require_live_acceptance=True,
        block_unproven=bool(getattr(args, "require_live_acceptance", False)),
        live_acceptance_ttl_seconds=config.live_acceptance_ttl_seconds,
        allow_same_provider_model_independence=config.allow_same_provider_model_independence,
    )
    impl = pool.evaluate(store, IMPLEMENT, args.task)
    review = pool.evaluate(store, REVIEW, args.task, implementer=implementer)
    recent_use = {
        stage: [
            {"provider": provider, "used_at": used_at}
            for provider, used_at in pool.uses(store, stage)
        ]
        for stage in (IMPLEMENT, REVIEW)
    }
    cooldowns = _json_safe_cooldowns(active_cooldowns(store, config.provider_failure_cooldown_seconds))
    pauses = operator_pause_rows(store, adapter_by_name)
    provider_rows = []
    for adapter in sorted(adapters, key=lambda item: item.name):
        capacity = adapter.check_capacity()
        stage_commands = stage_command_summary(adapter)
        provider_rows.append(
            {
                "provider": adapter.name,
                "command": redact_command_secrets(shlex.join(adapter.command)),
                "stage_commands": stage_commands,
                "command_available": all(item["available"] for item in stage_commands.values()) if stage_commands else capacity == CapacityKind.AVAILABLE,
                "capacity": capacity,
                "capabilities": sorted(adapter.capabilities),
                "max_concurrency": _provider_max_concurrency(config, adapter.name),
                "live_acceptance": "not_run" if _latest_live_acceptance_payload(store, adapter.name) is None else "recorded",
                "live_status": live_acceptance_status(
                    store, adapter.name, "code" if "code" in adapter.capabilities else "review", ttl_seconds=config.live_acceptance_ttl_seconds, adapter=adapter
                ),
                "live_readiness": {
                    IMPLEMENT: _live_readiness(store, adapter.name, "code", config.live_acceptance_ttl_seconds, adapter=adapter) if "code" in adapter.capabilities else "not_applicable",
                    REVIEW: _live_readiness(store, adapter.name, "review", config.live_acceptance_ttl_seconds, adapter=adapter) if "review" in adapter.capabilities else "not_applicable",
                },
                "operator_pause": {"paused": is_provider_paused(store, adapter.name)},
                "recent_use": {
                    stage: next(
                        (
                            item
                            for item in reversed(recent_use[stage])
                            if item["provider"] == adapter.name
                        ),
                        None,
                    )
                    for stage in (IMPLEMENT, REVIEW)
                },
            }
        )
    payload = {
        "task_id": args.task,
        "implementer": implementer,
        "active_provider_profile": config.provider_profile,
        "selection_policy": config.provider_selection_policy,
        "pools": {stage: list(names) for stage, names in sorted(pools.items())},
        "provider_cooldowns": cooldowns,
        "provider_operator_pauses": pauses,
        "recent_use": recent_use,
        "providers": provider_rows,
        "stages": {
            IMPLEMENT: {
                "pool": list(pools.get(IMPLEMENT, ())),
                "available": any(v.eligible for v in impl),
                "verdicts": [v.to_dict() for v in impl],
            },
            REVIEW: {
                "pool": list(pools.get(REVIEW, ())),
                "available": any(v.eligible for v in review),
                "verdicts": [v.to_dict() for v in review],
            },
        },
    }
    store.close()
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"active provider profile: {config.provider_profile or '(default)'}")
    print(f"selection policy: {config.provider_selection_policy}")
    for stage, stage_payload in payload["stages"].items():
        state = "available" if stage_payload["available"] else "unavailable"
        print(f"{stage}: {state}")
        print(f"  pool: {', '.join(stage_payload['pool']) or '(empty)'}")
        if recent_use[stage]:
            last = recent_use[stage][-1]
            print(f"  most recent use: {last['provider']} at {last['used_at']}")
        else:
            print("  most recent use: never")
        for verdict in stage_payload["verdicts"]:
            print(f"  {verdict['provider']}: {verdict['reason']}")
    if cooldowns:
        for line in format_cooldowns(cooldowns):
            print(line)
    else:
        print("provider cooldowns: none")
    for line in format_operator_pauses(pauses):
        print(line)
    print(f"live acceptance freshness window: {config.live_acceptance_ttl_seconds / 86400:g} days (routing.live_acceptance_ttl_seconds)")
    for row in provider_rows:
        stages = "; ".join(
            f"{stage} {info['executable']} [{info['source']}{'' if info['available'] else ', NOT FOUND'}]"
            for stage, info in row["stage_commands"].items()
        )
        live = row["live_status"]
        age = "" if live["age_seconds"] is None else f", checked {live['age_seconds'] / 3600:.1f}h ago"
        cooling = next((c for c in cooldowns if c["provider"] == row["provider"]), None)
        print(
            f"provider {row['provider']} commands: {stages}; "
            f"command {'available' if row['command_available'] else 'NOT FOUND'}; "
            f"live check {live['state']}{age}; max concurrency {row['max_concurrency']}"
            + (f"; cooling down ({cooling['failure_class']})" if cooling else "")
        )
    return 0


def command_skills(args: argparse.Namespace) -> int:
    """Inspect the pinned built-in pack and deterministic task selection without writes."""
    project = Path(args.project).resolve()
    rows = builtin_skill_inventory()
    payload: dict[str, object] = {
        "project": str(project),
        "skills": rows,
        "count": len(rows),
        "provider_calls": 0,
        "network_calls": 0,
        "database_writes": 0,
    }
    if args.task:
        database = db_path(project)
        if not database.is_file():
            raise CapabilityRegistryError(f"unknown task: {args.task}")
        connection = sqlite3.connect(
            f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=2
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only = ON")
            task = connection.execute(
                "SELECT title FROM tasks WHERE id=?", (args.task,)
            ).fetchone()
            if task is None:
                raise CapabilityRegistryError(f"unknown task: {args.task}")
            frozen = connection.execute(
                "SELECT canonical_json FROM task_contracts WHERE task_id=?", (args.task,)
            ).fetchone()
            if frozen is not None:
                from .contracts import parse_contract

                contract = parse_contract(json.loads(str(frozen["canonical_json"])))
                contract_source = "frozen"
            else:
                from .contracts import load_contract

                contract = load_contract(project, args.task)
                contract_source = "project"
            payload.update(
                {
                    "task_id": args.task,
                    "task_title": str(task["title"]),
                    "contract_source": contract_source,
                    "selection": skill_selection_preview(str(task["title"]), contract),
                }
            )
        except (sqlite3.DatabaseError, json.JSONDecodeError) as exc:
            raise CapabilityRegistryError(f"cannot preview task skill selection: {exc}") from exc
        finally:
            connection.close()
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"bundled skills: {len(rows)} installed and pin-verified")
    for row in rows:
        print(
            f"{row['id']} origin={row['origin']} stages={','.join(row['stages'])} "
            f"installed=true integrity={row['integrity']} automatic=true"
        )
    if args.task:
        selection = payload["selection"]
        assert isinstance(selection, dict)
        stages = selection["stages"]
        assert isinstance(stages, dict)
        print(
            f"task={args.task} contract={payload['contract_source']} "
            "evidence=selection-preview-only"
        )
        for stage, selected in stages.items():
            assert isinstance(selected, list)
            print(f"{stage}: {','.join(selected) or '(none)'}")
    print("writes: none; provider calls: 0; network calls: 0; database writes: 0")
    return 0


def command_capabilities(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    action = getattr(args, "capability_command", None)
    if action is not None and args.task and action not in {"contract", "preflight"}:
        raise CapabilityRegistryError("--task is read-only usage inspection and cannot be combined with registry changes")
    if action == "register":
        permissions = args.permission
        if permissions is None:
            permissions = (
                ["workspace-read", "subprocess"]
                if args.kind == "mcp"
                else ["workspace-read"]
            )
        operation = plan_capability_registration if args.plan else register_capability
        payload = operation(
            project,
            capability_id=args.capability_id,
            kind=args.kind,
            source=args.source,
            providers=args.provider,
            stages=args.stage,
            permissions=permissions,
            enabled=args.enable,
            update=args.update,
        )
        return _print_capability_change(payload, args.json, plan=args.plan)
    if action == "vendor":
        operation = plan_capability_vendor if args.plan else vendor_capability
        payload = operation(
            project,
            capability_id=args.capability_id,
            kind=args.kind,
            source=Path(args.source),
            providers=args.provider,
            stages=args.stage,
            update=args.update,
        )
        return _print_capability_vendor(payload, args.json, plan=args.plan)
    if action in {"enable", "disable"}:
        enabled = action == "enable"
        operation = plan_capability_enabled if args.plan else set_capability_enabled
        payload = operation(project, args.capability_id, enabled)
        return _print_capability_change(payload, args.json, plan=args.plan)
    if action == "pin":
        operation = plan_capability_pin if args.plan else set_capability_pin
        payload = operation(project, args.capability_id)
        return _print_capability_change(payload, args.json, plan=args.plan)
    if action == "policy":
        operation = plan_skill_evidence_mode if args.plan else set_skill_evidence_mode
        payload = operation(project, args.skill_evidence_mode)
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            state = "plan (read-only)" if args.plan else "applied"
            print(
                f"skill evidence policy {state}: {payload['current_mode']} -> "
                f"{payload['skill_evidence_mode']}; changed={str(payload['changed']).lower()}"
            )
            if args.plan:
                print(
                    "writes: none; provider calls: 0; network calls: 0; "
                    "package installs: 0; database writes: 0"
                )
            else:
                print(f"registry: {payload['registry']}; written={str(payload['written']).lower()}")
        return 0
    if action == "discover":
        discovery = discover_capabilities(project, args.root)
        if args.registration_plan:
            if not args.provider or not args.stage:
                raise CapabilityRegistryError(
                    "--registration-plan requires at least one --provider and --stage"
                )
            payload = plan_discovered_registration(
                project,
                discovery,
                args.registration_plan,
                providers=args.provider,
                stages=args.stage,
            )
            return _print_capability_change(payload, args.json, plan=True)
        if args.provider or args.stage:
            raise CapabilityRegistryError(
                "--provider and --stage require --registration-plan"
            )
        if args.json:
            print(json.dumps(discovery, indent=2, sort_keys=True))
            return 0
        print(
            f"capability discovery (read-only): root={discovery['root']} "
            f"candidates={discovery['candidate_count']}"
        )
        for row in discovery["candidates"]:
            assert isinstance(row, dict)
            state = "valid" if row["valid"] else f"invalid ({row['reason']})"
            print(
                f"{row['id']} kind={row['kind']} source={row['source']} {state}; "
                f"registered={str(row['registered']).lower()} "
                f"runtime_installed={str(row['runtime_installed']).lower()} "
                f"available={str(row['available']).lower()} "
                f"usable={str(row['usable']).lower()} "
                "invocation=not-observed"
            )
        print(
            "writes: none; provider calls: 0; network calls: 0; package installs: 0; "
            "database writes: 0; subprocess calls: 0"
        )
        return 0
    if action == "contract":
        config = load_config(project)
        operation = plan_task_capabilities if args.plan else set_task_capabilities
        payload = operation(
            project,
            args.task,
            add=args.add or (),
            remove=args.remove or (),
            database=db_path(project),
            config=config,
        )
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            mode = "plan (read-only)" if args.plan else "applied"
            print(
                f"task capability selection {mode}: task={args.task} "
                f"changed={str(payload['changed']).lower()}"
            )
            print(
                "capability_refs: "
                + ", ".join(payload["proposed_capability_refs"] or ["(none)"])
            )
            print(
                f"contract={payload['contract']} rebind_required="
                f"{str(payload['rebind_required']).lower()}"
            )
            if args.plan:
                print(
                    "writes: none; provider calls: 0; network calls: 0; "
                    "package installs: 0; database writes: 0"
                )
            else:
                print(f"written={str(payload['written']).lower()}")
            if payload.get("next_command"):
                print(f"next: {payload['next_command']}")
        return 0
    if action == "preflight":
        payload = task_capability_preflight(
            project, args.task, load_config(project), database=db_path(project)
        )
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(
                f"task capability preflight: task={args.task} status={payload['status']} "
                f"policy={payload['skill_evidence_mode']} "
                f"binding={payload['policy_binding']['state']}"
            )
            for stage in payload["stages"]:
                assert isinstance(stage, dict)
                print(
                    f"{stage['stage']}: ready={str(stage['ready']).lower()} "
                    f"capabilities={','.join(stage['requested_capabilities']) or '(none)'} "
                    f"providers={','.join(stage['eligible_providers']) or '(none)'}"
                )
            print(
                "writes: none; provider calls: 0; network calls: 0; "
                "package installs: 0; database writes: 0"
            )
        return 0 if payload["ready"] else 2
    if args.task:
        payload = task_capability_report(project, db_path(project), args.task)
        payload.update(
            {
                "project": str(project),
                "registry": CAPABILITY_REGISTRY_PATH.as_posix(),
            }
        )
        rows = payload["capabilities"]
        assert isinstance(rows, list)
        history_available = payload["history_available"]
        task_exists = payload["task_exists"]
    else:
        rows = capability_inventory(project)
        history_available = None
        task_exists = None
        payload = {
            "project": str(project),
            "registry": CAPABILITY_REGISTRY_PATH.as_posix(),
            "skill_evidence_mode": skill_evidence_mode(project),
            "capabilities": rows,
        }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if not rows:
        print(
            f"No capabilities declared in {CAPABILITY_REGISTRY_PATH.as_posix()}; "
            f"skill evidence mode={payload['skill_evidence_mode']}"
        )
        return 0
    print(f"skill evidence mode={payload['skill_evidence_mode']}")
    if args.task:
        print(
            f"task={args.task} history_available={str(history_available).lower()} "
            f"task_exists={str(task_exists).lower()}"
        )
    for row in rows:
        assert isinstance(row, dict)
        usage = row.get("usage")
        counts = ""
        if isinstance(usage, dict):
            counts = (
                f" attached={usage['attached']} loaded={usage['loaded']} "
                f"invoked={usage['invoked']} evidence_missing={usage['evidence_missing']}"
            )
        if row.get("registered") is False:
            print(
                f"{row['id']} registered=false invocation={row['invocation']}{counts}"
            )
        else:
            print(
                f"{row['id']} kind={row['kind']} enabled={str(row['enabled']).lower()} "
                f"installed={str(row['installed']).lower()} adapter={str(row['adapter_supported']).lower()} "
                f"available={str(row['available']).lower()} usable={str(row['usable']).lower()} "
                f"integrity={row['integrity']} invocation={row['invocation']}{counts}"
            )
    return 0


def _print_capability_change(payload: dict[str, object], json_output: bool, *, plan: bool) -> int:
    if json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    inventory = payload["inventory"]
    assert isinstance(inventory, dict)
    mode = "plan (read-only)" if plan else "applied"
    print(f"capability {payload['operation']} {mode}: {inventory['id']}")
    print(
        f"installed={str(inventory['installed']).lower()} "
        f"available={str(inventory['available']).lower()} "
        f"enabled={str(inventory['enabled']).lower()} "
        f"usable={str(inventory['usable']).lower()}"
    )
    if plan:
        print("writes: none; provider calls: 0; network calls: 0; package installs: 0")
    else:
        print(f"registry: {payload['registry']}; changed={str(payload['changed']).lower()}")
    return 0


def _print_capability_vendor(payload: dict[str, object], json_output: bool, *, plan: bool) -> int:
    if json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    lifecycle = payload["lifecycle"]
    assert isinstance(lifecycle, dict)
    mode = "plan (read-only)" if plan else "applied"
    print(f"capability vendor {mode}: {payload['entry']['id']} -> {payload['destination']}")
    print(
        f"vendored={str(lifecycle['vendored']).lower()} "
        f"registered={str(lifecycle['registered']).lower()} "
        f"enabled={str(lifecycle['enabled']).lower()} "
        f"available={str(lifecycle['available']).lower()} "
        f"attached={str(lifecycle['attached']).lower()} "
        f"loaded={str(lifecycle['loaded']).lower()} "
        f"invoked={str(lifecycle['invoked']).lower()}"
    )
    if plan:
        print(
            "writes: none; provider calls: 0; network calls: 0; package installs: 0; "
            "subprocess calls: 0; user-home writes: 0"
        )
    else:
        print("registered disabled; explicit enable and task selection are still required")
    return 0


def _provider_max_concurrency(config, provider: str) -> int:
    spec = config.provider_specs.get(provider)
    if spec is not None and spec.max_concurrency is not None:
        return spec.max_concurrency
    return config.parallel.provider_max_concurrency


def _live_readiness(
    store: Store, provider: str, capability: str, ttl_seconds: float | None = None, *, adapter: object | None = None,
) -> dict[str, object]:
    ready, reason = live_provider_readiness(store, provider, capability, ttl_seconds=ttl_seconds, adapter=adapter)
    return {"ready": ready, "reason": reason}


def command_config(args: argparse.Namespace) -> int:
    config = load_config(Path(args.project).resolve(), Path(args.config).resolve() if args.config else None)
    display_database_url = redact_url_credentials(config.database_url) or "sqlite://default"
    provider_overrides = {
        name: redact_command_secrets(command) for name, command in sorted(config.provider_commands.items())
    }
    adapters = adapters_from_config(config)
    adapter_by_name = {adapter.name: adapter for adapter in adapters}
    pools = configured_stage_pools(config, adapters)
    effective_provider_commands = {
        adapter.name: redact_command_secrets(shlex.join(adapter.command))
        for adapter in sorted(adapters, key=lambda item: item.name)
    }
    provider_stage_commands = {adapter.name: stage_command_summary(adapter) for adapter in sorted(adapters, key=lambda item: item.name)}
    if args.json:
        print(
            json.dumps(
                {
                    "source": config.source,
                    "github": {
                        "owner": config.github.owner,
                        "repo": config.github.repo,
                        "configured": config.github.configured,
                    },
                    "database_url": display_database_url,
                    "provider_registry": {
                        "source": "project" if config.providers_explicit else "legacy_defaults",
                        "registered": sorted(adapter_by_name),
                        "authorization_configured": config.authorized_providers is not None,
                        "authorized_for_unattended": list(config.authorized_providers or ()),
                    },
                    "routing": {
                        "mode": config.routing_mode,
                        "single_agent_provider": config.single_agent_provider,
                        "provider_profile": config.provider_profile,
                        "stage_routes": dict(sorted(config.stage_routes.items())),
                        "provider_selection_policy": config.provider_selection_policy,
                        "pools": {stage: list(names) for stage, names in sorted(pools.items())},
                    },
                    "providers": effective_provider_commands,
                    "provider_stage_commands": provider_stage_commands,
                    "provider_overrides": provider_overrides,
                    "task_sources": [
                        {"name": source.name, "type": source.kind, "path": str(source.path)}
                        for source in config.task_sources
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"source: {config.source}")
    print(f"github.owner: {config.github.owner or ''}")
    print(f"github.repo: {config.github.repo or ''}")
    print(f"github.configured: {config.github.configured}")
    print(f"database_url: {display_database_url}")
    print(f"provider_registry.source: {'project' if config.providers_explicit else 'legacy_defaults'}")
    print(f"provider_registry.registered: {', '.join(sorted(adapter_by_name))}")
    print(f"routing.mode: {config.routing_mode}")
    print(f"routing.provider_profile: {config.provider_profile or ''}")
    print(f"routing.single_agent_provider: {config.single_agent_provider or ''}")
    print(f"routing.provider_selection_policy: {config.provider_selection_policy}")
    for stage, provider in sorted(config.stage_routes.items()):
        print(f"routing.stage.{stage}: {provider}")
    for stage, names in sorted(pools.items()):
        print(f"routing.pool.{stage}: {', '.join(names)}")
    for name, command in effective_provider_commands.items():
        print(f"provider.{name}: {command}")
        for stage, info in provider_stage_commands[name].items():
            if info["source"] == "override":
                print(f"provider.{name}.{stage}: {info['command']} (stage override)")
    for name, command in provider_overrides.items():
        print(f"provider_override.{name}: {command}")
    for source in config.task_sources:
        print(f"task_source.{source.name}: {source.kind} {source.path}")
    return 0


def command_config_migrate(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    explicit = Path(args.config) if args.config else None
    if explicit is not None:
        explicit = explicit.absolute() if args.write else explicit.resolve()
    path = config_path_for(project, explicit)
    result = write_provider_stage_command_migration(path) if args.write else plan_provider_stage_command_migration(path)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        return 0
    mode = "write" if args.write else "dry-run"
    print(f"config migration: {mode}")
    print(f"config: {result.config_path}")
    print(f"changed: {result.changed}")
    if result.backup_path:
        print(f"backup: {result.backup_path}")
    if result.changes:
        print("changes:")
        for change in result.changes:
            print(f"  - {change}")
    else:
        print("changes: none")
    if result.limitations:
        print("limitations:")
        for limitation in result.limitations:
            print(f"  - {limitation}")
    if not args.write and result.changed:
        print("run `stagemesh config migrate --write` to apply")
    return 0


def command_provider_profile(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    config_path = runtime_dir(project) / "config.json"
    if args.profile != "balanced":
        print(f"provider profile not found: {args.profile}", file=sys.stderr)
        return 2
    with edit_config(config_path) as edit:
        data = edit.data
        routing = data.setdefault("routing", {})
        if not isinstance(routing, dict):
            print("config error: routing must be an object", file=sys.stderr)
            return 2
        routing["provider_profile"] = "balanced"
        routing.setdefault("provider_selection_policy", "least_recently_used")
        loaded = load_config(project)
        configured = {adapter.name for adapter in adapters_from_config(loaded)}
        if not configured:
            print(
                "provider profile cannot be enabled: the project provider registry is empty; "
                "run `stagemesh init` after installing a provider or add one to config.json",
                file=sys.stderr,
            )
            return 2
        priorities = {
            name: spec.priority for name, spec in loaded.provider_specs.items() if spec.priority is not None
        }
        routing["pools"] = {
            stage: list(names) for stage, names in balanced_provider_pools(configured, priorities).items()
        }
        edit.write()
    payload = {"provider_profile": "balanced", "config": str(config_path), "routing": routing}
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print("provider profile: balanced")
        print(f"config: {config_path}")
    return 0

def command_backend(args: argparse.Namespace) -> int:
    config = load_config(Path(args.project).resolve(), Path(args.config).resolve() if args.config else None)
    probe = probe_backend(config.database_url, db_path(Path(args.project).resolve()))
    postgres_contract = postgres_schema_contract()
    display_database_url = redact_url_credentials(config.database_url) or "sqlite://default"
    ping_result = None
    migration_applied = None
    if args.migrate and probe.name != "postgres":
        migration_applied = False
    if (args.ping or args.migrate) and config.database_url and probe.name == "postgres":
        try:
            store = PostgresStore(config.database_url)
        except PostgresUnavailable as exc:
            print(f"backend error: {exc}", file=sys.stderr)
            return 2
        try:
            if args.migrate:
                store.migrate()
                migration_applied = True
            if args.ping:
                ping_result = store.ping()
        finally:
            store.close()
    if args.json:
        print(
            json.dumps(
                {
                    "name": probe.name,
                    "available": probe.available,
                    "reason": probe.reason,
                    "database_url": display_database_url,
                    "postgres_schema_contract": {
                        "table_count": len(postgres_contract["tables"]),
                        "tables": list(postgres_contract["tables"]),
                    },
                    "ping": ping_result,
                    "migration_applied": migration_applied,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"name: {probe.name}")
    print(f"available: {probe.available}")
    print(f"reason: {probe.reason}")
    print(f"postgres schema contract: {len(postgres_contract['tables'])} tables")
    if ping_result is not None:
        print(f"ping: {ping_result}")
    if migration_applied is not None:
        print(f"migration_applied: {migration_applied}")
    return 0


def command_provider_authorization(args: argparse.Namespace) -> int:
    """Show, without any model call, which providers may run unattended in this project and exactly what each would run."""
    from . import provider_authorization
    from .config import load_config as load_project_config
    from .providers import adapters_from_config

    previous = os.environ.get(provider_authorization.UNATTENDED_ENV)
    os.environ[provider_authorization.UNATTENDED_ENV] = "1"
    try:
        config = load_project_config(Path(args.project))
        adapters = adapters_from_config(config)
    finally:
        if previous is None:
            os.environ.pop(provider_authorization.UNATTENDED_ENV, None)
        else:
            os.environ[provider_authorization.UNATTENDED_ENV] = previous
    providers = []
    for adapter in adapters:
        stages = {}
        for capability in ("code", "review"):
            command = adapter.command_for(capability)
            stages[capability] = {"executable": command[0] if command else "", "model": provider_authorization.pinned_model(command)}
        providers.append({"provider": adapter.name, "authorized": adapter.denied is None, "denied": adapter.denied, "stages": stages})
    authorized = {adapter.name: adapter for adapter in adapters if adapter.denied is None}
    pools = configured_stage_pools(config, adapters)
    usable = {
        stage: [name for name in names if name in authorized and STAGE_CAPABILITY[stage] in authorized[name].capabilities]
        for stage, names in pools.items()
    }
    allow = config.authorized_providers
    problems = []
    if allow is None:
        problems.append("no explicit provider allowlist")
    else:
        problems += [f"{p['provider']} is allowlisted but denied: {p['denied']}" for p in providers if p["provider"] in allow and p["denied"]]
        problems += [f"{p['provider']} is authorized but not allowlisted" for p in providers if p["authorized"] and p["provider"] not in allow]
    report = {"allowlist": list(allow) if allow is not None else None, "providers": providers, "unattended_pools": usable, "problems": problems, "ok": not problems, "model_calls_made": 0}
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


def _authorized_verifiable_providers(project: Path, verifiable: tuple[str, ...]) -> tuple[str, ...] | None:
    """Allowlisted providers whose login can be checked. None when the project has no allowlist."""
    from .config import load_config

    allowed = load_config(project).authorized_providers
    if allowed is None:
        return None
    return tuple(name for name in allowed if name in verifiable)


def command_provider_auth(args: argparse.Namespace) -> int:
    """Report coding-CLI login state and API-billing environment variables. Makes no model call; prints no credential."""
    from . import provider_auth

    require_installed = bool(getattr(args, "require_installed", False))
    authorized = (
        _authorized_verifiable_providers(Path(args.project), provider_auth.PROVIDERS)
        if require_installed
        else None
    )
    if authorized is None:
        report = provider_auth.check(require_installed=require_installed)
    else:
        report = provider_auth.check(authorized, require_installed=require_installed)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for state in report["providers"]:
            print(f"{state['provider']}: installed={state['installed']} auth={state['auth_mode']} subscription={state['subscription']}")
        print("api billing environment: " + (", ".join(report["api_billing_environment"]) or "none"))
        print("ok" if report["ok"] else "BLOCKED: " + "; ".join(report["blockers"]))
    return 0 if report["ok"] else 1


def command_provider_acceptance(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    if getattr(args, "live", False) or getattr(args, "provider", None):
        if not args.provider:
            print("--live requires --provider", file=sys.stderr)
            return 2
        config = load_config(project)
        try:
            adapters = adapters_from_config(config)
        except ProviderValidationError as exc:
            print(f"provider config error: {exc}", file=sys.stderr)
            return 2
        adapter = next((item for item in adapters if item.name == args.provider), None)
        if adapter is None:
            print(f"provider not found: {args.provider}", file=sys.stderr)
            return 2
        result = run_live_provider_smoke(
            adapter,
            timeout_seconds=getattr(args, "timeout", None),
            keep_temp=args.keep_temp,
        )
        store = Store(db_path(project))
        store.migrate()
        try:
            record_live_provider_acceptance(store, result)
        finally:
            store.close()
        payload = {
            "status": result.status,
            "provider": result.provider,
            "execution_status": str(result.execution_status),
            "candidate_sha": result.candidate_sha,
            "file_ok": result.file_ok,
            "implementation_checked": result.implementation_checked,
            "review_checked": result.review_checked,
            "implementation_ready": result.implementation_ready,
            "review_ready": result.review_ready,
            "review_json_ok": result.review_json_ok,
            "failure_reason": result.failure_reason,
            "timed_out": result.timed_out,
            "timeout_seconds": result.timeout_seconds,
        }
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            for key, value in payload.items():
                print(f"{key}: {value}")
        return 0 if result.status == "PASS" else 1
    store = Store(db_path(project))
    store.migrate()
    result = run_provider_acceptance(store, project)
    if args.json:
        print(
            json.dumps(
                {
                    "status": result.status,
                    "chosen_provider": result.chosen_provider,
                    "execution_status": str(result.execution_status),
                    "capacity_failure_isolated": result.capacity_failure_isolated,
                    "single_agent_provider": result.single_agent_provider,
                    "review_provider": result.review_provider,
                },
                indent=2,
                sort_keys=True,
            )
        )
        store.close()
        return 0 if result.status == "PASS" else 1
    print(f"status: {result.status}")
    print(f"chosen_provider: {result.chosen_provider}")
    print(f"execution_status: {result.execution_status}")
    print(f"capacity_failure_isolated: {result.capacity_failure_isolated}")
    print(f"single_agent_provider: {result.single_agent_provider}")
    print(f"review_provider: {result.review_provider}")
    store.close()
    return 0 if result.status == "PASS" else 1


def command_provider_smoke(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    config = load_config(project)
    try:
        adapters = adapters_from_config(config)
    except ProviderValidationError as exc:
        print(f"provider config error: {exc}", file=sys.stderr)
        return 2
    adapter = next((item for item in adapters if item.name == args.provider), None)
    if adapter is None:
        print(f"provider not found: {args.provider}", file=sys.stderr)
        return 2
    result = run_live_provider_smoke(
        adapter,
        timeout_seconds=getattr(args, "timeout", None),
        keep_temp=args.keep_temp,
    )
    store = Store(db_path(project))
    store.migrate()
    try:
        record_live_provider_acceptance(store, result)
    finally:
        store.close()
    payload = {
        "status": result.status,
        "provider": result.provider,
        "execution_status": str(result.execution_status),
        "candidate_sha": result.candidate_sha,
        "file_ok": result.file_ok,
        "implementation_checked": result.implementation_checked,
        "review_checked": result.review_checked,
        "implementation_ready": result.implementation_ready,
        "review_ready": result.review_ready,
        "review_json_ok": result.review_json_ok,
        "failure_reason": result.failure_reason,
        "timed_out": result.timed_out,
        "timeout_seconds": result.timeout_seconds,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0 if result.status == "PASS" else 1
    for key, value in payload.items():
        print(f"{key}: {value}")
    return 0 if result.status == "PASS" else 1


def command_github_acceptance(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    result = run_github_acceptance(store)
    if args.json:
        print(
            json.dumps(
                {
                    "status": result.status,
                    "discovered": result.discovered,
                    "deferred_skipped": result.deferred_skipped,
                    "outbound_status": result.outbound_status,
                    "rate_limit_status": result.rate_limit_status,
                    "detected_repo": {
                        "owner": result.detected_owner,
                        "repo": result.detected_repo,
                    },
                },
                indent=2,
                sort_keys=True,
            )
        )
        store.close()
        return 0 if result.status == "PASS" else 1
    print(f"status: {result.status}")
    print(f"discovered: {result.discovered}")
    print(f"deferred_skipped: {result.deferred_skipped}")
    print(f"outbound_status: {result.outbound_status}")
    print(f"rate_limit_status: {result.rate_limit_status}")
    print(f"detected_repo: {result.detected_owner}/{result.detected_repo}")
    store.close()
    return 0 if result.status == "PASS" else 1


def command_release_readiness(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    output = WorkspaceBoundary(project).require_inside(Path(args.output).resolve())
    store = Store(db_path(project))
    store.migrate()
    try:
        data = release_readiness(
            project,
            include_acceptance=not args.skip_acceptance,
            run_checks=not args.skip_checks,
            store=store,
            candidate_sha=candidate_sha(project),
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        if args.json:
            print(json.dumps(data, indent=2, sort_keys=True))
            return 0
    finally:
        store.close()
    print(f"release-readiness: {output}")
    return 0


def command_validation_plan(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    try:
        task = store.get_task(args.task)
        if task is None:
            print(f"task not found: {args.task}", file=sys.stderr)
            return 2
        candidate = store.latest_candidate(args.task)
        changed: tuple[str, ...] = ()
        if candidate is not None:
            from .contract_binding import contract_for_candidate
            from .contracts import changed_files
            from .git import GitError

            bound = contract_for_candidate(store, args.task, candidate["sha"], project)
            contract = bound.contract
            try:
                changed = tuple(changed_files(project, candidate["sha"], bound.baseline_sha))
            except (GitError, OSError):
                changed = ()
        else:
            from .contracts import load_contract

            contract = load_contract(project, args.task)
        plan = derive_validation_plan(contract, changed)
        data = {
            "task_id": args.task,
            "task_title": task["title"],
            "candidate_sha": candidate["sha"] if candidate is not None else None,
            "changed_files": list(changed),
            "validation_plan": plan.to_dict(),
        }
        if args.json:
            print(json.dumps(data, indent=2, sort_keys=True))
            return 0
    finally:
        store.close()
    print(f"{args.task}: {plan.classification} {plan.risk_level}")
    for check in plan.planned_checks:
        print(f"- {check}")
    for reason in plan.escalation_reasons:
        print(f"escalation: {reason}")
    return 0


def command_completion_audit(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    output = WorkspaceBoundary(project).require_inside(Path(args.output).resolve())
    store = Store(db_path(project))
    store.migrate()
    data = completion_audit(store, candidate_sha(project), root=project)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    store.close()
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
        return 0
    print(f"completion-audit: {output}")
    return 0


def command_audit(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    if args.output:
        output = WorkspaceBoundary(project).require_inside(Path(args.output).resolve())
        export_audit_jsonl(store, output, args.limit, root=project)
        print(f"audit: {output}")
    elif args.json:
        print(
            json.dumps(
                {
                    "events": [
                        {
                            "id": event["id"],
                            "event_type": event["event_type"],
                            "payload": redact_mapping(json.loads(event["payload"])),
                            "created_at": event["created_at"],
                        }
                        for event in store.audit_events(args.limit)
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        for event in store.audit_events(args.limit):
            print(f"{event['id']} {event['event_type']} {event['created_at']}")
    store.close()
    return 0


def command_retries(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    registry = RetryRegistry(store)
    if args.retry_command == "fail":
        decision = registry.record_failure(args.key, args.reason)
        if args.json:
            print(
                json.dumps(
                    {
                        "key": decision.key,
                        "allowed": decision.allowed,
                        "attempts": decision.attempts,
                        "next_attempt_at": decision.next_attempt_at,
                        "reason": decision.reason,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            store.close()
            return 0
        print(f"{decision.key} attempts={decision.attempts} next_attempt_at={decision.next_attempt_at}")
    elif args.retry_command == "success":
        registry.record_success(args.key)
        if args.json:
            print(json.dumps({"key": args.key, "cleared": True}, indent=2, sort_keys=True))
            store.close()
            return 0
        print(f"{args.key} cleared")
    else:
        rows = store.retry_states()
        if args.json:
            print(
                json.dumps(
                    {
                        "retries": [
                            {
                                "key": row["key"],
                                "attempts": row["attempts"],
                                "next_attempt_at": row["next_attempt_at"],
                                "reason": row["reason"],
                            }
                            for row in rows
                        ],
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            store.close()
            return 0
        if not rows:
            print("retries: EMPTY")
        for row in rows:
            print(f"{row['key']} attempts={row['attempts']} next_attempt_at={row['next_attempt_at']} reason={row['reason']}")
    store.close()
    return 0


def command_evidence(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    if args.evidence_command == "capture-browser":
        try:
            report = capture_browser_evidence(
                store,
                project,
                args.task,
                server_command=parse_server_command(args.server_command_json),
                base_url=args.base_url,
                captures=tuple(parse_capture_request(value) for value in args.capture),
                browser=args.browser,
                startup_timeout_seconds=args.startup_timeout_seconds,
            )
        except BrowserEvidenceError as exc:
            store.close()
            print(f"browser evidence error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(f"task {args.task}: captured {len(report['artifacts'])} headless browser artifact(s) for {report['candidate_sha']}")
            print(f"  capture: {report['capture_id']}")
            print(f"  manifest: {report['manifest']}")
            for artifact in report["artifacts"]:
                print(f"  {artifact['name']}: {artifact['path']} ({artifact['css_viewport']})")
            print("  next: stagemesh run-window  # independent review inspects and binds these exact captures")
    elif args.evidence_command == "browser":
        candidate = store.latest_candidate(args.task)
        context = (
            browser_evidence_context(store, project, args.task, str(candidate["sha"]))
            if candidate is not None
            else None
        )
        if context is None:
            store.close()
            print(f"task {args.task}: no candidate-bound browser evidence", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(context, indent=2, sort_keys=True))
        else:
            print(f"task {args.task}: browser capture {context['capture_id']}")
            print(f"  candidate: {context['candidate_sha']}")
            print(f"  integrity: {'verified' if context['integrity_valid'] else 'FAILED'}")
            for artifact in context["artifacts"]:
                print(
                    f"  {artifact['name']}: {artifact['path']} "
                    f"({artifact['css_viewport']}, sha256:{str(artifact['sha256'])[:12]})"
                )
            decision = context.get("decision")
            print(
                f"  operator decision: {decision['decision']}"
                if isinstance(decision, dict)
                else "  operator decision: not required; independent review is pending"
            )
    elif args.evidence_command == "decide-browser":
        try:
            report = decide_browser_evidence(store, project, args.task, args.decision, args.reason)
        except BrowserEvidenceError as exc:
            store.close()
            print(f"browser evidence error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        elif report["decision"] == "FAIL":
            print(f"task {args.task}: browser evidence FAILED for {report['candidate_sha']}")
            print("  routed to IMPLEMENT with the exact-candidate visual finding; next: stagemesh run-window")
        else:
            print(f"task {args.task}: browser evidence accepted for {report['candidate_sha']} by {report['approver_id']}")
            print(f"  next: stagemesh retry-task --task {args.task}")
    elif args.evidence_command == "add":
        evidence_id = record_external_evidence(
            store,
            args.kind,
            args.status,
            args.url,
            candidate_sha=args.candidate_sha,
            notes=args.notes,
        )
        if args.json:
            current_candidate = candidate_sha(project)
            print(
                json.dumps(
                    {
                        "id": evidence_id,
                        "kind": args.kind,
                        "status": args.status.upper(),
                        "url": args.url,
                        "candidate_sha": args.candidate_sha,
                        "candidate_match": args.candidate_sha == current_candidate,
                        "notes": args.notes,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            store.close()
            return 0
        print(f"evidence: {evidence_id}")
    else:
        rows = external_evidence_records(store)
        if args.json:
            current_candidate = candidate_sha(project)
            print(
                json.dumps(
                    {
                        "candidate_sha": current_candidate,
                        "records": [
                            {
                                "id": row.id,
                                "kind": row.kind,
                                "status": row.status,
                                "url": row.url,
                                "candidate_sha": row.candidate_sha,
                                "candidate_match": row.candidate_sha == current_candidate,
                                "notes": row.notes,
                            }
                            for row in rows
                        ],
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            store.close()
            return 0
        if not rows:
            print("evidence: EMPTY")
        for row in rows:
            print(f"{row.id} {row.kind} {row.status} {row.candidate_sha or ''} {row.url}")
    store.close()
    return 0


def command_ci(args: argparse.Namespace) -> int:
    root = Path(args.project).resolve()
    results = default_gates(root, include_acceptance=not args.skip_acceptance)
    if args.future_feature_gate:
        results.append(broken_future_feature_gate(root))
    if args.json:
        print(
            json.dumps(
                {
                    "status": "PASS" if all(result.passed for result in results) else "FAIL",
                    "gates": [
                        {
                            "name": result.name,
                            "passed": result.passed,
                            "output": result.output[-4000:],
                        }
                        for result in results
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0 if all(result.passed for result in results) else 1
    for result in results:
        print(f"{result.name}: {'PASS' if result.passed else 'FAIL'}")
        if not result.passed and result.output:
            print(result.output[-4000:])
    return 0 if all(result.passed for result in results) else 1


def command_ci_wait(args: argparse.Namespace) -> int:
    decision = decide_ci_wait(args.status, args.elapsed_seconds, args.max_seconds)
    if args.json:
        print(
            json.dumps(
                {
                    "should_wait": decision.should_wait,
                    "release_worker": decision.release_worker,
                    "poll_after_seconds": decision.poll_after_seconds,
                    "reason": decision.reason,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(f"should_wait: {decision.should_wait}")
    print(f"release_worker: {decision.release_worker}")
    print(f"poll_after_seconds: {decision.poll_after_seconds}")
    print(f"reason: {decision.reason}")
    return 0


def command_ci_optimize_plan(args: argparse.Namespace) -> int:
    recommendation = recommend_batch_size(
        current_size=args.current_size,
        minimum_size=args.min_size,
        maximum_size=args.max_size,
        queue_delay_seconds=args.queue_delay_seconds,
        runner_utilization=args.runner_utilization,
        recent_failure_rate=args.recent_failure_rate,
    )
    payload = {
        "mutation_performed": False,
        "recommendation": recommendation.to_dict(),
        "schema": "stagemesh.ci-optimization-plan/1",
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print(f"recommended_size: {recommendation.recommended_size}")
    print(f"action: {recommendation.action}")
    print(f"reason: {recommendation.reason}")
    print("mutation_performed: False")
    return 0


def command_remote_hosting_plan(args: argparse.Namespace) -> int:
    path = Path(args.file).resolve()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RemoteHostingPlanError("plan file must be readable UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise RemoteHostingPlanError("plan root must be an object")
    plan = validate_remote_hosting_plan(payload)
    result = plan.to_dict()
    result["listener_changed"] = False
    result["remote_server_started"] = False
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    print(f"status: {result['status']}")
    print(f"digest: {plan.digest}")
    print("listener_changed: False")
    print("remote_server_started: False")
    return 0


def command_queue_reconcile(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    store = Store(db_path(project))
    store.migrate()
    config = load_config(project)
    sync_sources = not args.no_sync
    if sync_sources:
        _sync_all_sources(store, project, config, None)
    report = reconcile_queue(
        store,
        ReconcileOptions(
            write=args.write,
            park_design_decisions=args.park_design_decisions,
            unblock_retryable=args.unblock_retryable,
        ),
        sync_sources=sync_sources,
    )
    store.close()
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return 0

    print(f"queue reconcile: {'WRITE' if args.write else 'DRY RUN'}")
    print("counts: " + ", ".join(f"{key}={value}" for key, value in sorted(report.counts().items())))
    actions = report.actions
    if not actions:
        print("actions: none")
    else:
        print("actions:")
        for item in actions:
            prefix = "applied" if item.applied else "would apply"
            print(f"  {prefix}: {item.action} {item.task_id} - {item.reason}")
    real = [item for item in report.items if item.classification in {"runnable", "retryable_blocked", "needs_decision"}]
    if real:
        print("real queue items:")
        for item in real:
            print(f"  {item.task_id} {item.stage}/{item.status}: {item.classification} - {item.title}")
    else:
        print("real queue items: none")
    if not args.write and actions:
        print("next: rerun with --write to apply listed actions")
    return 0


_PRIMARY_COMMAND_HELP = {
    "init": "Initialize or safely refresh project-local StageMesh setup",
    "doctor": "Explain project readiness, blockers, and the next safe action",
    "run-window": "Run a bounded, supervised development window",
    "status": "Show the current task ledger status",
    "queue": "Inspect or reconcile the task queue",
    "task-doctor": "Explain one task's state and next action",
    "provider-auth": "Check provider installation and login state without a model call",
    "capabilities": "Inspect and manage project-local skills, MCP servers, and plugins",
    "config": "Inspect the effective project configuration",
    "ui": "Open the local read-only-by-default operator UI",
    "audit": "Read or export the durable audit trail",
}

_COMMAND_GROUPS = (
    (
        "everyday",
        "Everyday project operation",
        tuple(_PRIMARY_COMMAND_HELP),
    ),
    (
        "task",
        "Task planning, inspection, repair, and recovery",
        (
            "diagnose",
            "rebind-contract",
            "contract-check",
            "spec-audit",
            "workload-preflight",
            "rebaseline-task",
            "finding-disposition",
            "delivery-unblock",
            "approve-planning",
            "attach-objective",
            "refresh-planning-challenge",
            "advance-baseline",
            "survivor-wave",
            "follow-up",
            "activity",
            "activity-periods",
            "efficiency",
            "task-timing",
            "queue-run",
            "queue-control",
            "handoff",
            "continue",
            "worktrees",
            "plan",
            "retry-task",
            "run-ready",
            "project-smoke",
            "profile",
            "recover-stale",
            "recover-implementation-identity",
            "recover-infrastructure-operation",
            "adopt-candidate",
            "health",
            "validation-plan",
            "validation-bootstrap",
        ),
    ),
    (
        "provider",
        "Provider and capability diagnostics",
        (
            "cooldown",
            "provider",
            "provider-profile",
            "capacity",
            "skills",
            "provider-authorization",
            "provider-acceptance",
            "provider-smoke",
            "github-acceptance",
        ),
    ),
    (
        "automation",
        "Automation, distributed-worker, and local service internals",
        (
            "driver",
            "test-observation",
            "backend",
            "worker",
            "operator",
            "serve",
            "dashboard",
            "demo",
            "work",
            "registry",
            "retries",
            "evidence",
            "ci-wait",
            "autonomy",
        ),
    ),
    (
        "release",
        "Release, acceptance, CI, and deployment planning",
        (
            "release-readiness",
            "release",
            "report",
            "acceptance-report",
            "acceptance-matrix",
            "end-to-end-acceptance",
            "completion-audit",
            "ci",
            "ci-optimize-plan",
            "remote-hosting-plan",
        ),
    ),
)


def _top_level_commands(parser: argparse.ArgumentParser) -> tuple[str, ...]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return tuple(sorted(action.choices))
    return ()


def _command_catalog(parser: argparse.ArgumentParser) -> dict[str, object]:
    commands = _top_level_commands(parser)
    available = set(commands)
    groups = {
        key: [name for name in names if name in available]
        for key, _description, names in _COMMAND_GROUPS
    }
    grouped = {name for names in groups.values() for name in names}
    if ungrouped := sorted(available - grouped):
        groups["uncategorized"] = ungrouped
    return {
        "schema": "stagemesh.command-catalog/1",
        "commands": list(commands),
        "default_help": [name for name in _PRIMARY_COMMAND_HELP if name in available],
        "groups": groups,
    }


def _format_command_catalog(parser: argparse.ArgumentParser) -> str:
    catalog = _command_catalog(parser)
    groups = catalog["groups"]
    assert isinstance(groups, dict)
    descriptions = {key: description for key, description, _names in _COMMAND_GROUPS}
    lines = [
        "StageMesh command catalog",
        "",
        "Normal `stagemesh --help` shows the everyday interface. Existing advanced commands remain compatible.",
    ]
    for key, names in groups.items():
        assert isinstance(key, str) and isinstance(names, list)
        lines.extend(("", f"{descriptions.get(key, key.title())}:", "  " + "  ".join(names)))
    lines.extend(("", "Use `stagemesh COMMAND --help` for command-specific options."))
    return "\n".join(lines)


def _curate_default_command_help(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    visible = []
    for choice in sub._choices_actions:
        if choice.dest not in _PRIMARY_COMMAND_HELP:
            continue
        choice.help = _PRIMARY_COMMAND_HELP[choice.dest]
        visible.append(choice)
    sub._choices_actions[:] = visible


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stagemesh")
    parser.add_argument("--project", default=".")
    parser.add_argument("--version", action="store_true", help="Print the StageMesh version, install path and provenance, then exit")
    parser.add_argument("--help-all", action="store_true", help="Show the complete categorized command catalog, including advanced commands")
    parser.add_argument("--command-catalog-json", action="store_true", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=False, metavar="COMMAND")
    init = sub.add_parser("init", help=_PRIMARY_COMMAND_HELP["init"])
    init.add_argument("--task")
    init.add_argument("--register", action="store_true")
    init.add_argument("--registry", default=str(Path.home() / ".stagemesh" / "registry.json"))
    init.add_argument(
        "--test-command",
        help="Safely create or replace only the generated placeholder profile with this explicitly confirmed test command",
    )
    init.add_argument(
        "--authorize-provider",
        action="append",
        metavar="NAME",
        help="Authorize one detected coding agent for unattended project work; repeat for additional agents",
    )
    init.add_argument(
        "--use-gh-auth",
        action="store_true",
        help="Use the authenticated GitHub CLI for bounded issue sync and StageMesh label setup in non-interactive initialization",
    )
    init.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="Create setup files but return success even when readiness blockers remain; never claims the project is ready",
    )
    init.add_argument(
        "--governance-profile",
        choices=GOVERNANCE_PROFILES,
        help="Configure a fail-closed governed development profile during initialization",
    )
    init.add_argument("--planner-provider", help="Authorized provider responsible for governed planning")
    init.add_argument("--challenger-provider", help="Distinct authorized provider responsible for plan challenge")
    init.add_argument("--approval-authority-id", help="Stable accountable authority id recorded in planning approvals")
    init.add_argument("--approver-id", help="Stable identity permitted to approve governed plans")
    init.add_argument("--json", action="store_true")
    init.set_defaults(func=command_init)
    doctor = sub.add_parser("doctor", help=_PRIMARY_COMMAND_HELP["doctor"])
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument("--no-network", action="store_true", help="Do not ask GitHub for open wave PRs")
    doctor.add_argument(
        "--strict-live",
        action="store_true",
        help="Release mode: fail (exit 1) unless every provider has a fresh passing `provider-acceptance --live` result",
    )
    doctor.set_defaults(func=command_doctor)
    diagnose_cmd = sub.add_parser(
        "diagnose", help="Explain why a task keeps failing: failing evidence, comparison across candidates, category, next step"
    )
    diagnose_cmd.add_argument("--task", required=True)
    diagnose_cmd.add_argument("--threshold", type=int, help="Identical failures that count as a repeat (default: config, 2)")
    diagnose_cmd.add_argument("--provider", help="Also run a separate read-only diagnostic provider pass with this provider")
    diagnose_cmd.add_argument("--json", action="store_true")
    diagnose_cmd.set_defaults(func=command_diagnose)
    rebind = sub.add_parser("rebind-contract", help="Re-read .stagemesh/contracts/<id>.json and replace the task's frozen contract (audited; never edit SQLite)")
    rebind.add_argument("--task", required=True)
    rebind.add_argument("--validate", action="store_true", help="Validate the latest candidate against the new contract and advance if it passes")
    rebind.add_argument("--force", action="store_true", help="Accept that passed evidence bound to the old contract stops counting (it is kept as history)")
    rebind.add_argument("--reason", help="Why the contract changed (recorded in the audit event)")
    amendment = rebind.add_mutually_exclusive_group()
    amendment.add_argument("--from-manifest", metavar="COMMIT:PATH", help="Bind exact file operations from a reviewed Git manifest")
    amendment.add_argument("--add-required-tests", type=Path, metavar="FILE", help="Append approved named checks from a JSON list before implementation")
    rebind.add_argument("--allow-workflow-modification", action="store_true", help="Permit only existing workflow modifications declared in the manifest")
    rebind.add_argument("--review-invariant", type=int, action="append", default=[], metavar="INDEX", help="Explicitly classify an ambiguous legacy invariant as a review requirement (one-based frozen index; repeatable; --reason required)")
    rebind.add_argument("--command-invariant", type=int, action="append", default=[], metavar="INDEX", help="Explicitly classify a legacy invariant as an executable command (one-based frozen index; repeatable)")
    rebind.add_argument("--plan", action="store_true", help="Preview the rebind and evidence invalidation without changing task bindings or running validation")
    rebind.add_argument("--json", action="store_true")
    rebind.set_defaults(func=command_rebind_contract)
    contract_check = sub.add_parser(
        "contract-check",
        help="Validate a contract's parseability, canonical size and planned gates before labelling an issue stagemesh:ready (exit 2 if not)",
    )
    contract_check.add_argument("--task", help="Check .stagemesh/contracts/<task>.json")
    contract_check.add_argument("--file", help="Check this contract file instead")
    contract_check.add_argument("--require-spec", action="store_true", help="Fail unless the contract cites at least one existing non-empty spec_refs file")
    contract_check.add_argument("--json", action="store_true")
    contract_check.set_defaults(func=command_contract_check)
    spec_audit = sub.add_parser(
        "spec-audit",
        help="Read-only structural audit of configured specification authority (safe for opt-in CI or scheduling)",
    )
    spec_audit.add_argument("--json", action="store_true")
    spec_audit.set_defaults(func=command_spec_audit)
    workload_preflight = sub.add_parser(
        "workload-preflight",
        help="Read-only queue-wide workload, source, scope and capability admission audit",
    )
    workload_preflight.add_argument(
        "--snapshot",
        help="Explicit workload snapshot path (unattended dispatch always uses the canonical project path)",
    )
    workload_preflight.add_argument("--json", action="store_true")
    workload_preflight.set_defaults(func=command_workload_preflight)
    rebase = sub.add_parser("rebaseline-task", help="Move a stale task baseline to the candidate's merge-base with the integration ref (audited)")
    rebase.add_argument("--task", required=True)
    rebase.add_argument("--to", required=True, metavar="INTEGRATION_REF", help="Integration ref the baseline is recomputed against")
    rebase.add_argument("--validate", action="store_true", help="Re-validate the latest candidate afterwards and advance if it passes")
    rebase.add_argument("--force", action="store_true", help="Proceed in ambiguous cases (candidate not based on the baseline, diverged history)")
    rebase.add_argument("--reason", help="Why the baseline moved (recorded in the audit event)")
    rebase.add_argument("--json", action="store_true")
    rebase.set_defaults(func=command_rebaseline_task)
    disposition = sub.add_parser(
        "finding-disposition",
        help="Record an explicit, evidenced decision about an unresolved adverse review finding (nothing else lets a candidate proceed past it)",
    )
    disposition.add_argument("--task", required=True)
    disposition.add_argument("--finding", required=True, help="Finding id as shown in the block reason or `stagemesh diagnose`")
    disposition.add_argument("--disposition", required=True, choices=("refuted_with_evidence", "waived_by_owner"))
    disposition.add_argument("--actor", required=True, help="Who decided (a person or the owning role)")
    disposition.add_argument(
        "--evidence", required=True, action="append",
        help="Reference supporting the decision; repeatable. `review-evidence:<id>` / `validation-evidence:<id>` resolve in the ledger "
        "(refuting a finding needs an independent passing review); anything else (commit, PR comment URL) is recorded as stated",
    )
    disposition.add_argument("--rationale", required=True)
    disposition.add_argument("--json", action="store_true")
    disposition.set_defaults(func=command_finding_disposition)
    delivery_unblock = sub.add_parser(
        "delivery-unblock",
        help="Clear a recorded external delivery blocker (missing push/PR permission) after access was granted; the next window retries once",
    )
    delivery_unblock.add_argument("--task", required=True)
    delivery_unblock.add_argument("--actor", required=True)
    delivery_unblock.add_argument("--reason", required=True, help="What changed (for example: write access granted to the token)")
    delivery_unblock.add_argument("--json", action="store_true")
    delivery_unblock.set_defaults(func=command_delivery_unblock)
    approve_planning = sub.add_parser(
        "approve-planning",
        help="Operator-only: record accountable approval of the task's current frozen planning spec (requires planning_gate.approval_authority)",
    )
    approve_planning.add_argument("--task", required=True)
    approve_planning.add_argument("--json", action="store_true")
    approve_planning.set_defaults(func=command_approve_planning)
    attach_objective = sub.add_parser("attach-objective", help="Attach a terminal task to its accountable objective plan")
    attach_objective.add_argument("--task", required=True)
    attach_objective.add_argument("--objective", required=True)
    attach_objective.add_argument("--expected-attachment", help="Exact current attachment digest for authorized supersession")
    attach_objective.add_argument("--json", action="store_true")
    attach_objective.set_defaults(func=command_attach_objective)
    refresh_planning_challenge = sub.add_parser(
        "refresh-planning-challenge",
        help="Operator-only: preserve and retire a non-accepting planning challenge so the next run challenges the current plan again",
    )
    refresh_planning_challenge.add_argument("--task", required=True)
    refresh_planning_challenge.add_argument(
        "--reason", required=True, help="Why the existing non-accepting challenge must be run again (recorded in the audit trail)"
    )
    refresh_planning_challenge.add_argument("--json", action="store_true")
    refresh_planning_challenge.set_defaults(func=command_refresh_planning_challenge)
    advance = sub.add_parser(
        "advance-baseline",
        help="Move a task's baseline forward to the integration ref, reset its idle worktree and restart IMPLEMENT (audited; old state preserved)",
    )
    advance.add_argument("--task", required=True)
    advance.add_argument("--to", metavar="REF", help="Ref to advance the baseline to (default: the integration ref / current branch)")
    advance.add_argument("--reason", help="Why the baseline moved (recorded in the audit event)")
    advance.add_argument("--yes", action="store_true", help="Confirm: the task worktree is reset and IMPLEMENT restarts (required)")
    advance.add_argument("--json", action="store_true")
    advance.set_defaults(func=command_advance_baseline)
    wave = sub.add_parser(
        "survivor-wave",
        help="Run a bounded set of stuck or open tasks end to end (advance stale baselines, bounded concurrency, open PRs; never merges)",
    )
    wave.add_argument("--tasks", required=True, help="Comma-separated task ids, e.g. 155,156,159")
    wave.add_argument("--concurrency", type=int, default=2, help="Tasks running at once (default 2)")
    wave.add_argument("--max-steps-per-task", type=int, default=12, help="Step budget for each task (default 12)")
    wave.add_argument("--to", metavar="REF", help="Ref stale baselines are advanced to (default: where this wave lands work: wave/staging, or the integration branch in local mode)")
    wave.add_argument("--no-advance-baselines", action="store_true", help="Do not advance stale baselines")
    wave.add_argument(
        "--integration",
        choices=("pr", "local"),
        default="pr",
        help="pr (default): land work on the wave/staging branch, open a PR per DONE task, leave local main alone. "
        "local: land work on the integration branch itself (local main moves), open no PRs",
    )
    wave.add_argument("--no-pr", action="store_true", help="Do not open a PR for tasks that reach DONE (PR mode: they stay on the wave/staging branch)")
    wave.add_argument("--stop-on-blocked", action="store_true", help="Stop starting tasks as soon as one is blocked")
    wave.add_argument("--report", metavar="PATH", help="Also write the JSON report to this file")
    wave.add_argument("--json", action="store_true")
    wave.set_defaults(func=command_survivor_wave)
    window = sub.add_parser(
        "run-window",
        allow_abbrev=False,
        help="Unattended bounded run: pick eligible tasks, run them in PR mode until the time budget, stop safely, print one report (merging requires command or project opt-in)",
        description="Safe by default: plain `stagemesh run-window` runs in PR mode for 45m with concurrency 2 and 8 steps per task, "
        "merges only with explicit command or project opt-in (override with --pr-only), and keeps the normal preflight and stop rules.",
    )
    window.add_argument("--label", action=_SingleLabelAction, help="Exact source label required for new admissions; saved in the reported scope")
    window.add_argument("--resume-scope", help="Resume this saved scope, retaining its label")
    window.add_argument("--clear-label", action="store_true", help="Explicitly clear the resumed scope's label (audited)")
    window.add_argument("--duration", default="45m", help="Time budget, e.g. 2h, 90m, 45s (default 45m). Running tasks finish; nothing new starts after it")
    window.add_argument("--concurrency", type=int, default=None, help="Coding processes to keep busy when independent work is ready (PR-only default 2; automatic merging default 1)")
    window.add_argument("--verification-concurrency", type=int, default=2, help="Separate planning, validation, review and integration process capacity (default 2)")
    window.add_argument("--max-steps-per-task", type=int, default=8, help="Step budget for each task (default 8)")
    window.add_argument("--max-tasks", type=int, default=10, help="Most tasks to attempt in one window (default 10)")
    window.add_argument("--tasks", help="Restrict the window to these comma-separated task ids (default: every eligible task)")
    window.add_argument(
        "--providers", "--agents", dest="providers", metavar="NAMES",
        help="Use only this comma-separated subset of globally enabled coding agents for this run (for example: agy,codex); does not change project configuration",
    )
    window.add_argument("--integration", choices=("pr", "local"), default="pr", help="pr (default, recommended unattended): work goes to wave/staging and PRs, local main stays put")
    merge_choice = window.add_mutually_exclusive_group()
    merge_choice.add_argument("--pr-only", action="store_true", help="Open PRs for manual merging; overrides the project automatic-merge default")
    window.add_argument("--merge-policy", choices=("hosted", "stagemesh"), help="Explicit automatic-merge policy; stagemesh requires a configured trusted check app")
    merge_choice.add_argument("--auto-merge-ff", action="store_true", help="Opt in: parallel development, then serialized PR landing after named green hosted checks; fast-forward origin and local integration branch")
    window.add_argument("--required-checks", default="", help="Comma-separated hosted check names required by --auto-merge-ff; missing checks never count as green")
    window.add_argument("--no-pr", action="store_true", help="Do not open PRs (PR mode: finished work stays on the staging branch)")
    window.add_argument("--draft-pr", action="store_true", help="Require a hosted draft pull request in PR-only mode")
    window.add_argument("--ci-mode", choices=("immediate", "batch"), default="immediate", help="CI publishing mode: immediate (default: publish each task PR individually) or batch (combine compatible tasks and publish only the terminal candidate)")
    window.add_argument("--batch-ci", action="store_true", default=False, help=argparse.SUPPRESS)
    window.add_argument("--no-advance-baselines", action="store_true", help="Do not advance stale baselines")
    window.add_argument("--strict-live", action="store_true", help="Release mode: refuse to start unless providers have fresh passing live acceptance results")
    window.add_argument("--allow-stale-runtime", action="store_true", help="Start even though the installed CLI is stale (development only; reported in the output)")
    window.add_argument("--plan", action="store_true", help="Read-only: run the preflight checks and show what would be picked, start nothing")
    window.add_argument("--report", metavar="PATH", help="Write the JSON report here (default: .stagemesh/reports/run-window/<timestamp>.json, created automatically)")
    window.add_argument("--verbose", action="store_true", help="Show detailed terminal diagnostics, including all preflight checks and task exclusions")
    window.add_argument("--no-progress", action="store_true", help="Do not stream live progress lines to stderr")
    window.add_argument("--heartbeat", type=float, default=60.0, metavar="SECONDS", help="Seconds of silence before a running step prints a heartbeat line (default 60, 0 = off)")
    window.add_argument(
        "--follow-up", action="store_true",
        help="Authorize ONE scheduled follow-up per delivery this window leaves pending (deferred publication, or a PR waiting for "
        "hosted checks). Its authority is this invocation's own: it may publish unless --no-pr, and merge only when automatic merging "
        "was requested here. It ends itself when delivered, blocked or expired and removes its schedule.",
    )
    window.add_argument("--follow-up-interval", default="10m", metavar="DURATION", help="How often a scheduled follow-up wakes (default 10m)")
    window.add_argument("--follow-up-ttl", default="24h", metavar="DURATION", help="How long a follow-up may keep trying before it ends with one blocker (default 24h)")
    window.add_argument("--json", action="store_true")
    window.set_defaults(func=command_run_window)
    follow = sub.add_parser(
        "follow-up",
        help="Wake, list, cancel or re-arm a delivery follow-up (normally run by the schedule `run-window --follow-up` created)",
    )
    follow.add_argument("--key", help="Follow-up key as shown in the window report")
    follow.add_argument("--list", action="store_true", help="List active follow-ups")
    follow.add_argument("--cancel", action="store_true", help="Operator decision: end this follow-up and remove its schedule")
    follow.add_argument("--rearm", action="store_true", help="Operator decision: allow the next `run-window --follow-up` to arm a fresh follow-up for this task")
    follow.add_argument("--reason", default="cancelled by the operator")
    follow.add_argument("--json", action="store_true")
    follow.set_defaults(func=command_follow_up)
    driver = sub.add_parser(
        "driver",
        help="Opt-in Windows-local continuous run-window supervisor (install, status, pause, resume, stop, uninstall, tick)",
    )
    driver_sub = driver.add_subparsers(dest="driver_command", required=True)
    driver_install = driver_sub.add_parser(
        "install",
        help="Explicitly install the reversible Windows Task Scheduler supervisor; does not run a window immediately",
    )
    driver_install.add_argument(
        "--acknowledge-provider-use",
        action="store_true",
        help="Required acknowledgement that later scheduled ticks may invoke the already configured provider CLIs",
    )
    driver_install.add_argument(
        "--use-project-config",
        action="store_true",
        help="Resolve install defaults from the driver object in .stagemesh/config.json",
    )
    driver_install.add_argument(
        "--plan",
        action="store_true",
        help="Read-only preview of the resolved config and scheduler command; creates no runtime state or schedule",
    )
    driver_install.add_argument("--interval", default=None, help="Scheduler interval (legacy default 10m)")
    driver_install.add_argument("--window-duration", default=None, help="Bound for each run-window tick (legacy default 45m)")
    driver_install.add_argument("--concurrency", type=int, default=None)
    driver_install.add_argument("--max-tasks", type=int, default=None)
    driver_install.add_argument("--max-steps-per-task", type=int, default=None)
    driver_install.add_argument("--max-consecutive-failures", type=int, default=None)
    driver_install.add_argument(
        "--auto-merge-ff",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Explicitly authorize (or override project authorization for) the existing guarded merge policy",
    )
    driver_install.add_argument("--strict-live", action=argparse.BooleanOptionalAction, default=None)
    driver_install.add_argument(
        "--integration",
        choices=("pr", "local"),
        default=None,
        help="'pr' (default) opens PRs; 'local' integrates into the project's local base branch and is for disposable acceptance projects only",
    )
    driver_install.add_argument("--json", action="store_true")
    driver_install.set_defaults(func=command_driver)
    observation = sub.add_parser(
        "test-observation",
        help="Emit one validated STAGEMESH_TEST_OBSERVATION line for CI/test harness diagnosis",
    )
    observation.add_argument("--test-id", required=True)
    observation.add_argument("--test-path", required=True, help="Project-relative test file path")
    observation.add_argument("--expected", required=True, choices=("success", "failure"))
    observation.add_argument("--failure-code")
    changed = observation.add_mutually_exclusive_group(required=True)
    changed.add_argument("--provider-made-change", dest="provider_made_change", action="store_true")
    changed.add_argument("--provider-made-no-change", dest="provider_made_change", action="store_false")
    observation.set_defaults(func=command_test_observation)
    for name, help_text in (
        ("status", "Show durable state, scheduler presence, interrupted ticks and the last outcome"),
        ("pause", "Pause new admissions; active work drains under existing queue policy"),
        ("resume", "Resume admissions and recreate the exact project-owned schedule"),
        ("stop", "Stop admissions and remove the project-owned schedule"),
        ("uninstall", "Remove the project-owned schedule and driver config; preserve ledger and logs"),
        ("tick", "Run one bounded, single-instance supervised run-window cycle"),
    ):
        command = driver_sub.add_parser(name, help=help_text)
        command.add_argument("--json", action="store_true")
        if name in {"pause", "resume", "stop", "uninstall"}:
            command.add_argument("--reason", default=f"operator requested driver {name}")
        if name == "stop":
            command.add_argument("--terminate-running", action="store_true")
        if name == "tick":
            command.add_argument("--log-file", default=None, help="Append this tick's output to a file (used by the scheduled action)")
        command.set_defaults(func=command_driver)
    activity = sub.add_parser("activity", help="Read bounded task, execution and audit activity without changing project state")
    activity.add_argument("--state", choices=("open", "closed"))
    activity.add_argument("--task", dest="task_id")
    activity.add_argument("--stage", choices=tuple(stage.value for stage in Stage))
    activity.add_argument("--provider")
    activity.add_argument("--source", help="Exact linked task-source kind, for example github")
    activity.add_argument("--source-status", help="Exact linked source status, for example OPEN or CLOSED")
    activity.add_argument(
        "--source-history",
        action="store_true",
        help="Include durable linked-source close/reopen transitions",
    )
    activity.add_argument(
        "--task-event",
        choices=("status_changed", "rework_required"),
        help="Exact durable task-history occurrence kind",
    )
    activity.add_argument(
        "--task-status",
        choices=tuple(status.value for status in TaskStatus),
        help="Exact current task status or task-transition destination",
    )
    activity.add_argument(
        "--task-history",
        action="store_true",
        help="Include durable task block/reopen/rework occurrences",
    )
    activity.add_argument(
        "--retry-kind",
        choices=("automatic_provider", "blocked_reentry", "remediation", "operator"),
        help="Exact typed retry occurrence kind",
    )
    activity.add_argument(
        "--retry-state",
        choices=("QUEUED", "CLAIMED", "RUNNING", "SUCCEEDED", "FAILED", "UNKNOWN", "SUPERSEDED"),
        help="Exact durable retry execution state",
    )
    activity.add_argument(
        "--retry-history",
        action="store_true",
        help="Include typed automatic, remediation and operator retry occurrences",
    )
    activity.add_argument(
        "--evidence-kind",
        choices=("VALIDATION", "REVIEW", "INTEGRATION"),
        help="Exact typed evidence occurrence kind",
    )
    activity.add_argument(
        "--evidence-status",
        choices=("PASSED", "FAILED", "CAPACITY", "UNKNOWN"),
        help="Exact typed evidence outcome",
    )
    activity.add_argument(
        "--evidence-history",
        action="store_true",
        help="Include typed validation, review and integration outcomes",
    )
    activity.add_argument("--since", metavar="ISO8601", help="Inclusive instant with a UTC offset")
    activity.add_argument("--until", metavar="ISO8601", help="Exclusive instant with a UTC offset")
    activity.add_argument("--last", metavar="Nd", help="Activity in the last N 24-hour days, for example 7d")
    activity.add_argument("--period", choices=("today", "yesterday", "week", "month"))
    activity.add_argument("--limit", type=int, default=50)
    activity.add_argument("--offset", type=int, default=0)
    activity.add_argument("--json", action="store_true")
    activity.set_defaults(func=command_activity)
    activity_periods = sub.add_parser(
        "activity-periods",
        help="Read recorded active intervals and opened/completed series without reconstructing legacy history",
    )
    activity_periods.add_argument("--since", required=True, metavar="ISO8601")
    activity_periods.add_argument("--until", required=True, metavar="ISO8601")
    activity_periods.add_argument("--bucket", choices=("day", "week"), default="day")
    activity_periods.add_argument("--timezone", default="UTC", help="IANA timezone, for example America/Chicago")
    activity_periods.add_argument("--task", dest="task_id")
    activity_periods.add_argument("--activity-project", help="Exact stored task project")
    activity_periods.add_argument("--source", help="Exact stored task source")
    activity_periods.add_argument("--limit", type=int, default=50, help="Active intervals per page (1-200)")
    activity_periods.add_argument("--offset", type=int, default=0, help="Active interval page offset (0-999)")
    activity_periods.add_argument("--json", action="store_true")
    activity_periods.set_defaults(func=command_activity_periods)

    efficiency = sub.add_parser(
        "efficiency",
        help="Provider attempts, equivalent-failure retries, checks run/reused, validation time and provider-reported usage (unknown is never zero)",
    )
    efficiency.add_argument("--task", action="append", help="Limit to this task (repeatable)")
    efficiency.add_argument("--json", action="store_true")
    efficiency_action = efficiency.add_mutually_exclusive_group()
    efficiency_action.add_argument("--import-observation", metavar="PATH", help="Record one operator usage observation")
    efficiency_action.add_argument("--allocate-subscriptions", action="store_true", help="Estimate subscription cost per verified merged task")
    efficiency.set_defaults(func=command_efficiency)
    queue = sub.add_parser("queue", help="Inspect and reconcile the StageMesh task queue without starting work")
    queue_sub = queue.add_subparsers(dest="queue_command", required=True)
    reconcile = queue_sub.add_parser(
        "reconcile",
        help="Classify queue entries and optionally apply audited cleanup actions (dry-run by default)",
    )
    reconcile.add_argument("--write", action="store_true", help="Apply the explicitly enabled reconciliation actions")
    reconcile.add_argument(
        "--park-design-decisions",
        action="store_true",
        help="Retire tasks blocked on unresolved review findings as audited decision items",
    )
    reconcile.add_argument(
        "--unblock-retryable",
        action="store_true",
        help="Reopen blocked tasks that are not source-retired and not waiting on a design decision",
    )
    reconcile.add_argument("--no-sync", action="store_true", help="Do not sync configured task sources before reconciling")
    reconcile.add_argument("--json", action="store_true")
    reconcile.set_defaults(func=command_queue_reconcile)
    doctor_task = sub.add_parser("task-doctor", help="Read-only task summary: claims, candidate, baseline, contract, failures, findings, diagnosis, next command")
    doctor_task.add_argument("--task", required=True)
    doctor_task.add_argument("--to", metavar="INTEGRATION_REF", help="Integration ref to compare the baseline with (default: configured ref or current branch)")
    doctor_task.add_argument("--json", action="store_true")
    doctor_task.set_defaults(func=command_task_doctor)
    timing_cmd = sub.add_parser("task-timing", help="Read-only per-execution timing (actor, started, finished, duration, result) and a task timing summary")
    timing_cmd.add_argument("--task", required=True)
    timing_cmd.add_argument("--verbose", action="store_true", help="Show task, candidate SHA, started and finished times")
    timing_cmd.add_argument("--json", action="store_true")
    timing_cmd.set_defaults(func=command_task_timing)
    queue_cmd = sub.add_parser(
        "queue-run", help="Run several ready tasks at once when their contracts do not conflict (strict admission, serial integration)"
    )
    queue_cmd.add_argument(
        "--legacy-unsafe",
        action="store_true",
        help="Required to run: queue-run is legacy/raw queue execution. Production-safe unattended work uses `run-window`",
    )
    queue_cmd.add_argument(
        "--sweep-worktrees",
        action="store_true",
        help="Also sweep obsolete StageMesh worktrees at startup (legacy queue-run does not by default)",
    )
    queue_cmd.add_argument("--concurrency", type=int, required=True, metavar="N", help="Maximum tasks running at once")
    queue_cmd.add_argument(
        "--focus",
        help="Only admit OPEN tasks whose title, labels, source metadata or task metadata match this text",
    )
    queue_cmd.add_argument(
        "--label",
        action=_SingleLabelAction,
        help="Only admit OPEN tasks that carry exactly this task-source label (case-insensitive exact match, never title text); out-of-label work is never a fallback, admitted, or automatically recovered. Safety housekeeping (dead claim/execution cleanup, worktree sweeps) stays global (releases provably dead ownership only) and never admits or runs out-of-label work",
    )
    queue_cmd.add_argument(
        "--sprint",
        help="Only admit OPEN tasks whose title, labels, source metadata or task metadata match this sprint/week name",
    )
    queue_cmd.add_argument(
        "--require-live-acceptance",
        action="store_true",
        help="Refuse providers that have no passing `provider-acceptance --live` result (default: only providers whose live check failed are skipped)",
    )
    queue_cmd.add_argument("--max-steps", type=int, default=50, help="Step budget for each task")
    queue_cmd.add_argument("--no-auto-plan", action="store_true", help="Refuse tasks without a contract instead of auto-planning one")
    queue_cmd.add_argument("--no-wait-for-providers", action="store_true", help="Exit after temporary provider exhaustion instead of waiting for cooldown recovery")
    queue_cmd.add_argument("--json", action="store_true")
    queue_cmd.add_argument("--provider", help="Provider name to use for implementation (e.g. claude, codex)")
    queue_cmd.add_argument("--dry-run", action="store_true", help="Use FakeExecutor instead of a real provider")
    queue_cmd.set_defaults(func=command_queue_run)
    queue_cmd.add_argument("--resume-scope", help="Resume the saved scope")
    queue_cmd.add_argument("--clear-label", action="store_true")
    queue_control = sub.add_parser("queue-control", help="Pause, resume, stop or inspect queue admission")
    queue_control_sub = queue_control.add_subparsers(dest="queue_control_command", required=True)
    queue_pause = queue_control_sub.add_parser("pause", help="Pause new queue admissions; running tasks continue")
    queue_pause.add_argument("--reason")
    queue_pause.add_argument("--json", action="store_true")
    queue_pause.set_defaults(func=command_queue_control)
    queue_resume = queue_control_sub.add_parser("resume", help="Resume queue admissions after a pause")
    queue_resume.add_argument("--reason")
    queue_resume.add_argument("--json", action="store_true")
    queue_resume.set_defaults(func=command_queue_control)
    queue_stop = queue_control_sub.add_parser("stop", help="Stop new queue admissions; running tasks finish unless termination is requested")
    queue_stop.add_argument("--reason")
    queue_stop.add_argument("--terminate-running", action="store_true", help="Terminate active provider work through the audited stop path")
    queue_stop.add_argument("--json", action="store_true")
    queue_stop.set_defaults(func=command_queue_control)
    queue_control_status = queue_control_sub.add_parser("status", help="Show current queue admission state and active executions")
    queue_control_status.add_argument("--json", action="store_true")
    queue_control_status.set_defaults(func=command_queue_control)
    handoff = sub.add_parser("handoff", help="Package state for review without copy-paste")
    handoff_sub = handoff.add_subparsers(dest="handoff_command", required=True)
    handoff_export = handoff_sub.add_parser(
        "export", help="Write a redacted, read-only JSON handoff package (git, tasks, queue state, executions, tests, scope, next action)"
    )
    handoff_export.add_argument("--out", help="Output file inside the project (default: .stagemesh/handoff/<UTC timestamp>.json)")
    handoff_export.add_argument("--to", metavar="INTEGRATION_REF", help="Integration ref to diff against (default: configured ref or origin/HEAD)")
    handoff_export.add_argument("--force", action="store_true", help="Overwrite --out if it exists")
    handoff_export.add_argument("--json", action="store_true", help="Print the written path and schema instead of a sentence")
    handoff_export.set_defaults(func=command_handoff_export)
    cont = sub.add_parser("continue")
    cont.add_argument(
        "--once",
        action="store_true",
        help="Run a single coordinator pass (legacy behavior) instead of supervising one task to completion",
    )
    cont.add_argument("--choose", "--interactive", dest="choose", action="store_true", help="Pick among eligible tasks interactively")
    cont.add_argument("--no-auto-plan", action="store_true", help="Refuse instead of generating a missing change contract")
    cont.add_argument("--max-steps", type=int, default=50, help="Step budget for the supervised default mode")
    cont.add_argument(
        "--parallel",
        type=int,
        metavar="N",
        help="Run up to N independent eligible tasks at once, each in its own worktree, with serialized integration",
    )
    cont.add_argument(
        "--label",
        action=_SingleLabelAction,
        help="Only admit OPEN tasks that carry exactly this task-source label (case-insensitive exact match); --task cannot bypass it; automatic blocked-task recovery is limited to labelled tasks",
    )
    cont.add_argument("--json", action="store_true")
    cont.add_argument("--verbose", action="store_true", help="Show provider selection and setup trace lines")
    cont.add_argument("--provider", help="Provider name to use for implementation (e.g. claude, codex)")
    cont.add_argument("--dry-run", action="store_true", help="Use FakeExecutor instead of a real provider")
    cont.add_argument("--task", dest="task", help="Run exactly one selected task id")
    cont.add_argument("--task-id", dest="task", help=argparse.SUPPRESS)
    cont.add_argument("--integration-ref", dest="integration_ref", help=argparse.SUPPRESS)  # survivor-wave PR mode: land on the staging ref
    cont.add_argument("--local-integration", action="store_true", help=argparse.SUPPRESS)
    cont.add_argument("--live-acceptance", choices=(LIVE_ACCEPTANCE_SKIP_FAILED, LIVE_ACCEPTANCE_REQUIRED), help=argparse.SUPPRESS)
    cont.add_argument("--providers", help=argparse.SUPPRESS)
    cont.add_argument("--retained-stage-only", action="store_true", help=argparse.SUPPRESS)
    cont.set_defaults(func=command_continue)
    cont.add_argument("--resume-scope", help="Resume a saved scope without widening its label")
    cont.add_argument("--clear-label", action="store_true", help="Explicitly clear --resume-scope's label")
    status = sub.add_parser("status", help=_PRIMARY_COMMAND_HELP["status"])
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=command_status)
    worktrees = sub.add_parser("worktrees", help="Inspect or reconcile StageMesh-owned task worktrees")
    worktrees_sub = worktrees.add_subparsers(dest="worktrees_command", required=True)
    worktrees_sweep = worktrees_sub.add_parser("sweep", help="Clean only provably obsolete StageMesh-owned worktrees")
    worktrees_sweep.add_argument("--dry-run", action="store_true", help="Explain cleanup decisions without removing worktrees")
    worktrees_sweep.add_argument("--json", action="store_true")
    worktrees_sweep.set_defaults(func=command_worktrees)
    plan = sub.add_parser("plan")
    plan.add_argument("file")
    plan.add_argument("--json", action="store_true")
    plan.set_defaults(func=command_plan)
    plan.add_argument("--resume-scope", help="Bind generated children to this saved label scope")
    plan.add_argument("--source-objective", help="Verified GitHub parent issue ID for scoped children")
    cooldown = sub.add_parser("cooldown", help="Show or clear providers StageMesh is resting after quota/auth/rate/no-progress failures")
    cooldown_sub = cooldown.add_subparsers(dest="cooldown_command")
    cooldown_list = cooldown_sub.add_parser("list", help="Show active provider cooldowns (default)")
    cooldown_list.add_argument("--json", action="store_true")
    cooldown_clear = cooldown_sub.add_parser("clear", help="End a cooldown now (after logging in or a quota reset)")
    cooldown_clear.add_argument("provider_name", nargs="?", help="Provider to clear; default: every provider in cooldown")
    cooldown_clear.add_argument("--provider", help="Same as the positional provider name")
    cooldown_clear.add_argument("--json", action="store_true")
    cooldown.add_argument("--json", action="store_true")
    cooldown.set_defaults(func=command_cooldown, cooldown_command="list", provider=None)
    cooldown_list.set_defaults(func=command_cooldown)
    cooldown_clear.set_defaults(func=command_cooldown)
    provider = sub.add_parser("provider", help="Pause, resume, or inspect automatic provider selection")
    provider_sub = provider.add_subparsers(dest="provider_command", required=True)
    for action in ("pause", "resume"):
        provider_action = provider_sub.add_parser(action)
        provider_action.add_argument("provider_name")
        provider_action.add_argument("--json", action="store_true")
        provider_action.set_defaults(func=command_provider)
    provider_status = provider_sub.add_parser("status")
    provider_status.add_argument("--json", action="store_true")
    provider_status.set_defaults(func=command_provider)
    provider_models = provider_sub.add_parser(
        "models", help="Inspect a piped provider model snapshot without invoking a provider",
    )
    provider_models.add_argument(
        "--provider", required=True, help="Configured provider that supplied the snapshot (agy or codex)",
    )
    provider_models.set_defaults(func=command_provider_models)
    provider_pin_model = provider_sub.add_parser(
        "pin-model", help="Preview or save a replacement for an existing Codex stage model pin",
    )
    provider_pin_model.add_argument("--provider", required=True, help="Registered provider (codex)")
    provider_pin_model.add_argument("--stage", required=True, help="Stage command to edit (IMPLEMENT or REVIEW)")
    provider_pin_model.add_argument("--model", required=True, help="Exact model ID")
    provider_pin_model.add_argument("--save", metavar="REVISION", help="Save the proposal using its preview revision")
    provider_pin_model.set_defaults(func=command_provider_pin_model)
    retry_task = sub.add_parser("retry-task", help="Return a BLOCKED task to OPEN with a fresh remediation budget")
    retry_task.add_argument("--task", required=True)
    retry_task.add_argument("--json", action="store_true")
    retry_task.set_defaults(func=command_retry_task)
    provider_profile = sub.add_parser("provider-profile", help="Use a built-in provider routing profile")
    provider_profile_sub = provider_profile.add_subparsers(dest="provider_profile_command", required=True)
    provider_profile_use = provider_profile_sub.add_parser("use", help="Persist a provider routing profile in project config")
    provider_profile_use.add_argument("profile", choices=["balanced"])
    provider_profile_use.add_argument("--json", action="store_true")
    provider_profile_use.set_defaults(func=command_provider_profile)
    run_ready_cmd = sub.add_parser(
        "run-ready", help="Run one ready task to completion under supervision (sync, select, tick, recover dead claims)"
    )
    run_ready_cmd.add_argument("--task", help="Run this task id instead of the single eligible OPEN task")
    run_ready_cmd.add_argument("--max-steps", type=int, default=50)
    run_ready_cmd.add_argument("--provider", help="Provider name to use for implementation")
    run_ready_cmd.add_argument("--providers", help=argparse.SUPPRESS)
    run_ready_cmd.add_argument("--dry-run", action="store_true", help="Use FakeExecutor instead of a real provider")
    run_ready_cmd.add_argument("--choose", "--interactive", dest="choose", action="store_true", help="Pick among eligible tasks interactively")
    run_ready_cmd.add_argument("--no-auto-plan", action="store_true", help="Refuse instead of generating a missing change contract")
    run_ready_cmd.add_argument("--json", action="store_true")
    run_ready_cmd.add_argument("--verbose", action="store_true", help="Show provider selection and setup trace lines")
    run_ready_cmd.set_defaults(func=command_run_ready)
    run_ready_cmd.add_argument("--label", action=_SingleLabelAction, help="Exact source label required for new admissions")
    run_ready_cmd.add_argument("--resume-scope", help="Resume the saved scope")
    run_ready_cmd.add_argument("--clear-label", action="store_true")
    smoke_cmd = sub.add_parser(
        "project-smoke", help="Check this project's profile is safe and usable by this StageMesh version (no implementation runs)"
    )
    smoke_cmd.add_argument("--task", action="append", help="Show the type, contract and gates this task would get (repeatable)")
    smoke_cmd.add_argument(
        "--dry-run-selection", action="store_true", help="Also dry-run task selection and auto-planning against discovered tasks"
    )
    smoke_cmd.add_argument("--json", action="store_true")
    smoke_cmd.set_defaults(func=command_project_smoke)
    profile_cmd = sub.add_parser("profile", help="Validate the project profile; --task shows the contract it would generate")
    profile_cmd.add_argument("--task", help="Task id to explain (read-only)")
    profile_cmd.add_argument("--json", action="store_true")
    profile_cmd.set_defaults(func=command_profile)
    validation_bootstrap = sub.add_parser("validation-bootstrap", help=argparse.SUPPRESS)
    validation_bootstrap.set_defaults(func=command_validation_bootstrap)
    recover = sub.add_parser("recover-stale", help="Release stale claims/executions whose process is provably dead (--release-unknown for an inspected unknown one)")
    recover.add_argument("--task", required=True)
    recover.add_argument(
        "--release-unknown",
        action="store_true",
        help="Operator override: terminalize ONE running execution whose process identity is unknown (needs --execution and --reason)",
    )
    recover.add_argument("--execution", help="Execution id to release with --release-unknown")
    recover.add_argument("--reason", help="What you inspected that shows the execution is dead (recorded in the audit log)")
    recover.add_argument("--json", action="store_true")
    recover.set_defaults(func=command_recover_stale)
    infrastructure_cmd = sub.add_parser(
        "recover-infrastructure-operation",
        help="Preview or record an exact operator decision for one corrected infrastructure failure",
    )
    infrastructure_cmd.add_argument("--task", required=True)
    infrastructure_cmd.add_argument("--evidence-dir", help="Directory holding the verified correction receipts")
    infrastructure_cmd.add_argument("--checkpoint", help="Exact native preserved checkpoint commit")
    infrastructure_cmd.add_argument("--workload-seconds", type=int, help="Approved maximum implementation duration for this checkpoint")
    infrastructure_cmd.add_argument("--inactivity-seconds", type=int, help="Approved inactivity allowance after provider startup")
    infrastructure_cmd.add_argument("--remaining-work", help="Bounded implementation work left in the approved manifest")
    infrastructure_cmd.add_argument("--approve-digest", help="Exact decision digest from a current preview")
    infrastructure_cmd.add_argument("--supersede-grant", help="Exact unused grant to replace on its descendant runtime")
    infrastructure_cmd.add_argument("--json", action="store_true")
    infrastructure_cmd.set_defaults(func=command_recover_infrastructure_operation)
    identity_cmd = sub.add_parser(
        "recover-implementation-identity",
        help="Audited recovery of a legacy candidate's implementer identity from a proven successful implementation execution",
    )
    identity_cmd.add_argument("--task", required=True)
    identity_cmd.add_argument("--candidate", required=True, help="Exact full candidate sha")
    identity_cmd.add_argument("--execution", required=True, help="Id of the successful IMPLEMENTATION execution that produced it")
    identity_cmd.add_argument("--reason", required=True, help="Evidence that justifies the recovery (recorded in the audit log)")
    identity_cmd.add_argument("--json", action="store_true")
    identity_cmd.set_defaults(func=command_recover_implementation_identity)
    adopt = sub.add_parser("adopt-candidate", help="Register an existing commit as the task's latest candidate")
    adopt.add_argument("--task", required=True)
    adopt.add_argument("--sha", required=True)
    adopt.add_argument("--producer", default="manual-reconciliation")
    adopt.add_argument("--validate", action="store_true", help="Run validation and advance to REVIEW on pass")
    adopt.add_argument("--json", action="store_true")
    adopt.set_defaults(func=command_adopt_candidate)
    health_cmd = sub.add_parser("health")
    health_cmd.add_argument("--json", action="store_true")
    health_cmd.set_defaults(func=command_health)
    capacity = sub.add_parser("capacity")
    capacity.add_argument(
        "--primary",
        default=None,
        help="Legacy fallback provider. Required with --primary-down or --secondary-down.",
    )
    capacity.add_argument(
        "--secondary",
        default=None,
        help="Legacy fallback provider. Required with --primary-down or --secondary-down.",
    )
    capacity.add_argument("--primary-down", action="store_true")
    capacity.add_argument("--secondary-down", action="store_true")
    capacity.add_argument("--task", help="Evaluate task-scoped provider cooldowns and review independence")
    capacity.add_argument(
        "--require-live-acceptance",
        action="store_true",
        help="Show eligibility as a run with --require-live-acceptance would see it (providers never live-checked are ineligible)",
    )
    capacity.add_argument("--json", action="store_true")
    capacity.set_defaults(func=command_capacity)
    skills = sub.add_parser(
        "skills",
        help="Read-only inventory of the pinned built-in skill pack; --task previews deterministic selection",
    )
    skills.add_argument("--task", help="Preview automatic implementation, remediation and review choices for this task")
    skills.add_argument("--json", action="store_true")
    skills.set_defaults(func=command_skills)
    capabilities = sub.add_parser(
        "capabilities",
        help="Inspect project-local capability declarations without installing or invoking them",
    )
    capabilities.add_argument(
        "--task",
        help="Read durable attached/loaded/invoked evidence for one task without mutating runtime state",
    )
    capabilities.add_argument("--json", action="store_true")
    capabilities.set_defaults(func=command_capabilities)
    capability_sub = capabilities.add_subparsers(dest="capability_command")
    capability_register = capability_sub.add_parser(
        "register",
        help="Register one already-present project-local capability; never downloads or invokes it",
    )
    capability_register.add_argument("capability_id")
    capability_register.add_argument("--kind", required=True, choices=("skill", "mcp", "claude-plugin"))
    capability_register.add_argument("--source", required=True, help="Project-relative existing source path")
    capability_register.add_argument("--provider", action="append", required=True)
    capability_register.add_argument("--stage", action="append", required=True, choices=("IMPLEMENT", "REVIEW"))
    capability_register.add_argument(
        "--permission",
        action="append",
        help="Declared permission (defaults to the least-privilege set for the selected kind)",
    )
    capability_register.add_argument(
        "--enable",
        action="store_true",
        help="Explicitly enable the new entry; default registration is disabled",
    )
    capability_register.add_argument(
        "--update",
        action="store_true",
        help="Explicitly replace an existing declaration with the supplied fields",
    )
    capability_register.add_argument("--plan", action="store_true", help="Validate and preview without writing")
    capability_register.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    capability_register.set_defaults(func=command_capabilities)
    capability_vendor = capability_sub.add_parser(
        "vendor",
        help="Copy one reviewed local source into the project and register it disabled",
    )
    capability_vendor.add_argument("capability_id")
    capability_vendor.add_argument(
        "--kind", required=True, choices=("skill", "mcp", "claude-plugin")
    )
    capability_vendor.add_argument(
        "--source",
        required=True,
        help="Explicit local SKILL.md or skill directory, MCP manifest, or plugin directory",
    )
    capability_vendor.add_argument("--provider", action="append", required=True)
    capability_vendor.add_argument(
        "--stage", action="append", required=True, choices=("IMPLEMENT", "REVIEW")
    )
    capability_vendor.add_argument(
        "--plan", action="store_true", help="Validate and preview without writing"
    )
    capability_vendor.add_argument(
        "--update",
        action="store_true",
        help="Explicitly replace the matching vendored source and leave it disabled",
    )
    capability_vendor.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    capability_vendor.set_defaults(func=command_capabilities)
    for name in ("enable", "disable"):
        capability_state = capability_sub.add_parser(
            name,
            help=f"{name.title()} exactly one registered capability without attaching or invoking it",
        )
        capability_state.add_argument("capability_id")
        capability_state.add_argument("--plan", action="store_true", help="Validate and preview without writing")
        capability_state.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        capability_state.set_defaults(func=command_capabilities)
    capability_pin = capability_sub.add_parser(
        "pin",
        help="Preview or pin one capability to its current validated project-local content",
    )
    capability_pin.add_argument("capability_id")
    capability_pin.add_argument("--plan", action="store_true", help="Validate and preview without writing")
    capability_pin.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    capability_pin.set_defaults(func=command_capabilities)
    capability_policy = capability_sub.add_parser(
        "policy",
        help="Preview or set the project skill-load evidence policy without invoking providers",
    )
    capability_policy.add_argument(
        "skill_evidence_mode",
        choices=(ATTACHMENT_REQUIRED, OBSERVED_LOAD_REQUIRED),
    )
    capability_policy.add_argument(
        "--plan", action="store_true", help="Validate and preview without writing"
    )
    capability_policy.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    capability_policy.set_defaults(func=command_capabilities)
    capability_discover = capability_sub.add_parser(
        "discover",
        help="Inspect one explicit project-local subtree for capability candidates without writing",
    )
    capability_discover.add_argument(
        "--root", required=True, help="Project-relative directory to inspect without following links"
    )
    capability_discover.add_argument(
        "--registration-plan",
        metavar="CANDIDATE_ID",
        help="Preview registration of exactly one discovered candidate without writing",
    )
    capability_discover.add_argument("--provider", action="append")
    capability_discover.add_argument(
        "--stage", action="append", choices=("IMPLEMENT", "REVIEW")
    )
    capability_discover.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    capability_discover.set_defaults(func=command_capabilities)
    capability_contract = capability_sub.add_parser(
        "contract",
        help="Preview or apply explicit capability refs in one project task contract",
    )
    capability_contract.add_argument("--task", required=True)
    capability_contract.add_argument("--add", action="append", help="Registered capability id to add")
    capability_contract.add_argument("--remove", action="append", help="Capability id to remove")
    capability_contract.add_argument("--plan", action="store_true", help="Validate and preview without writing")
    capability_contract.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    capability_contract.set_defaults(func=command_capabilities)
    capability_preflight = capability_sub.add_parser(
        "preflight",
        help="Read-only provider/stage routing preflight for one task's requested capabilities",
    )
    capability_preflight.add_argument("--task", required=True)
    capability_preflight.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    capability_preflight.set_defaults(func=command_capabilities)
    config = sub.add_parser("config", help=_PRIMARY_COMMAND_HELP["config"])
    config.add_argument("--config")
    config.add_argument("--json", action="store_true")
    config.set_defaults(func=command_config)
    config_sub = config.add_subparsers(dest="config_command")
    config_migrate = config_sub.add_parser("migrate", help="Migrate legacy review providers to per-stage provider commands")
    config_migrate.add_argument("--config")
    config_migrate.add_argument("--write", action="store_true", help="Write the migrated config after creating a backup")
    config_migrate.add_argument("--json", action="store_true")
    config_migrate.set_defaults(func=command_config_migrate)
    backend = sub.add_parser("backend")
    backend.add_argument("--config")
    backend.add_argument("--ping", action="store_true")
    backend.add_argument("--migrate", action="store_true")
    backend.add_argument("--json", action="store_true")
    backend.set_defaults(func=command_backend)
    provider_authorization_parser = sub.add_parser(
        "provider-authorization", help="Show which providers may run unattended in this project and what each would run (no model call)"
    )
    provider_authorization_parser.set_defaults(func=command_provider_authorization)
    provider_auth_parser = sub.add_parser(
        "provider-auth", help="Check coding-CLI login state and API-billing variables without any model call"
    )
    provider_auth_parser.add_argument("--json", action="store_true")
    provider_auth_parser.add_argument(
        "--require-installed",
        action="store_true",
        help=(
            "Block unless each verifiable CLI authorized for this project is installed. "
            "Without an allowlist, claude and codex are both required."
        ),
    )
    provider_auth_parser.set_defaults(func=command_provider_auth)
    provider_acceptance = sub.add_parser("provider-acceptance")
    provider_acceptance.add_argument("--provider", help="Configured provider name to exercise with --live")
    provider_acceptance.add_argument("--live", action="store_true", help="Run the provider against a temporary one-file fixture")
    provider_acceptance.add_argument("--timeout", type=float, help="Timeout in seconds for provider live acceptance smoke check")
    provider_acceptance.add_argument("--keep-temp", action="store_true", help="Keep the temporary live fixture for debugging")
    provider_acceptance.add_argument("--json", action="store_true")
    provider_acceptance.set_defaults(func=command_provider_acceptance)
    provider_smoke = sub.add_parser("provider-smoke", help="Run one configured provider against a temporary one-file fixture")
    provider_smoke.add_argument("--provider", required=True, help="Configured provider name to exercise")
    provider_smoke.add_argument("--timeout", type=float, help="Timeout in seconds for provider smoke check")
    provider_smoke.add_argument("--keep-temp", action="store_true", help="Keep the temporary smoke repository for debugging")
    provider_smoke.add_argument("--json", action="store_true")
    provider_smoke.set_defaults(func=command_provider_smoke)
    github_acceptance = sub.add_parser("github-acceptance")
    github_acceptance.add_argument("--json", action="store_true")
    github_acceptance.set_defaults(func=command_github_acceptance)
    readiness = sub.add_parser("release-readiness")
    readiness.add_argument("--output", default=".stagemesh/release-readiness.json")
    readiness.add_argument("--skip-acceptance", action="store_true")
    readiness.add_argument("--skip-checks", action="store_true")
    readiness.add_argument("--json", action="store_true")
    readiness.set_defaults(func=command_release_readiness)
    validation_plan = sub.add_parser("validation-plan")
    validation_plan.add_argument("--task", required=True)
    validation_plan.add_argument("--json", action="store_true")
    validation_plan.set_defaults(func=command_validation_plan)
    worker = sub.add_parser("worker")
    worker.add_argument("worker_id")
    worker.add_argument("--provider", default="local")
    worker.add_argument("--capability", action="append")
    worker.add_argument("--lease-seconds", type=float, default=300)
    worker.add_argument("--json", action="store_true")
    worker.set_defaults(func=command_worker)
    operator = sub.add_parser("operator")
    operator.add_argument("--json", action="store_true")
    operator.set_defaults(func=command_operator)
    serve = sub.add_parser("serve", help="serve the read-only-by-default operator API on loopback")
    serve.add_argument("--port", type=int, default=0, help="loopback port (default: ephemeral)")
    serve.add_argument(
        "--enable-control",
        action="store_true",
        help="explicitly enable bounded plan/confirm operator actions for this local session",
    )
    serve.add_argument("--json", action="store_true")
    serve.set_defaults(func=command_serve)
    ui = sub.add_parser("ui", help="open the read-only-by-default dashboard in a browser app window")
    ui.add_argument("--port", type=int, default=0, help="loopback port (default: ephemeral)")
    ui.add_argument(
        "--enable-control",
        action="store_true",
        help="explicitly enable bounded plan/confirm operator actions for this local session",
    )
    ui.add_argument(
        "--registry",
        help="explicit registry whose existing project stores get separate loopback servers and tokens",
    )
    ui.add_argument("--json", action="store_true")
    ui.set_defaults(func=command_ui)
    dashboard = sub.add_parser("dashboard")
    dashboard.add_argument("--output", default="stagemesh-dashboard.html")
    dashboard.add_argument("--json", action="store_true")
    dashboard.set_defaults(func=command_dashboard)
    demo = sub.add_parser("demo")
    demo.add_argument("--output", default=".stagemesh/demo-project")
    demo.add_argument("--json", action="store_true")
    demo.set_defaults(func=command_demo)
    release = sub.add_parser("release")
    release.add_argument("--candidate-sha", required=True)
    release.add_argument("--output", default="dist")
    release.add_argument("--json", action="store_true")
    release.set_defaults(func=command_release)
    work = sub.add_parser("work")
    work_sub = work.add_subparsers(dest="work_command", required=True)
    enqueue = work_sub.add_parser("enqueue")
    enqueue.add_argument("task_id")
    enqueue.add_argument("--stage", default="IMPLEMENT")
    enqueue.add_argument("--worker-id")
    enqueue.add_argument("--candidate-sha")
    enqueue.add_argument("--json", action="store_true")
    enqueue.set_defaults(func=command_work)
    poll = work_sub.add_parser("poll")
    poll.add_argument("worker_id")
    poll.add_argument("--limit", type=int, default=1)
    poll.add_argument("--lease-seconds", type=float, default=300)
    poll.add_argument("--json", action="store_true")
    poll.set_defaults(func=command_work)
    work_list = work_sub.add_parser("list")
    work_list.add_argument("--json", action="store_true")
    work_list.set_defaults(func=command_work)
    renew = work_sub.add_parser("renew")
    renew.add_argument("packet_id")
    renew.add_argument("worker_id")
    renew.add_argument("--json", action="store_true")
    renew.set_defaults(func=command_work)
    ack = work_sub.add_parser("ack")
    ack.add_argument("packet_id")
    ack.add_argument("--status", default="SUCCEEDED")
    ack.add_argument("--json", action="store_true")
    ack.set_defaults(func=command_work)
    work_export = work_sub.add_parser("export")
    work_export.add_argument("packet_id")
    work_export.add_argument("--output", required=True)
    work_export.add_argument("--json", action="store_true")
    work_export.set_defaults(func=command_work)
    ack_file = work_sub.add_parser("ack-file")
    ack_file.add_argument("packet_id")
    ack_file.add_argument("--status", default="SUCCEEDED")
    ack_file.add_argument("--output", required=True)
    ack_file.add_argument("--json", action="store_true")
    ack_file.set_defaults(func=command_work)
    import_ack_cmd = work_sub.add_parser("import-ack")
    import_ack_cmd.add_argument("file")
    import_ack_cmd.add_argument("--json", action="store_true")
    import_ack_cmd.set_defaults(func=command_work)
    registry = sub.add_parser("registry")
    registry.add_argument("--registry", default=str(Path.home() / ".stagemesh" / "registry.json"))
    registry.add_argument("--json", action="store_true")
    registry.set_defaults(func=command_registry)
    report = sub.add_parser("report")
    report.add_argument("--output")
    report.add_argument("--json", action="store_true")
    report.set_defaults(func=command_report)
    acceptance_report = sub.add_parser("acceptance-report")
    acceptance_report.add_argument("--output", default=".stagemesh/acceptance-report.json")
    acceptance_report.add_argument("--skip-acceptance", action="store_true")
    acceptance_report.add_argument("--json", action="store_true")
    acceptance_report.set_defaults(func=command_acceptance_report)
    acceptance_matrix = sub.add_parser("acceptance-matrix")
    acceptance_matrix.add_argument("--output", default=".stagemesh/acceptance-matrix.json")
    acceptance_matrix.add_argument("--json", action="store_true")
    acceptance_matrix.set_defaults(func=command_acceptance_matrix)
    e2e = sub.add_parser("end-to-end-acceptance")
    e2e.add_argument("--output", default=".stagemesh/end-to-end-acceptance.json")
    e2e.add_argument("--json", action="store_true")
    e2e.set_defaults(func=command_end_to_end_acceptance)
    audit = sub.add_parser("completion-audit")
    audit.add_argument("--output", default=".stagemesh/completion-audit.json")
    audit.add_argument("--json", action="store_true")
    audit.set_defaults(func=command_completion_audit)
    audit_log = sub.add_parser("audit", help=_PRIMARY_COMMAND_HELP["audit"])
    audit_log.add_argument("--output")
    audit_log.add_argument("--limit", type=int, default=500)
    audit_log.add_argument("--json", action="store_true")
    audit_log.set_defaults(func=command_audit)
    retries = sub.add_parser("retries")
    retry_sub = retries.add_subparsers(dest="retry_command")
    retry_list = retry_sub.add_parser("list")
    retry_list.add_argument("--json", action="store_true")
    retry_list.set_defaults(func=command_retries)
    retry_fail = retry_sub.add_parser("fail")
    retry_fail.add_argument("key")
    retry_fail.add_argument("--reason", default="failure")
    retry_fail.add_argument("--json", action="store_true")
    retry_fail.set_defaults(func=command_retries)
    retry_success = retry_sub.add_parser("success")
    retry_success.add_argument("key")
    retry_success.add_argument("--json", action="store_true")
    retry_success.set_defaults(func=command_retries)
    evidence = sub.add_parser("evidence")
    evidence_sub = evidence.add_subparsers(dest="evidence_command", required=True)
    evidence_add = evidence_sub.add_parser("add")
    evidence_add.add_argument("kind")
    evidence_add.add_argument("status")
    evidence_add.add_argument("url")
    evidence_add.add_argument("--candidate-sha")
    evidence_add.add_argument("--notes", default="")
    evidence_add.add_argument("--json", action="store_true")
    evidence_add.set_defaults(func=command_evidence)
    evidence_capture = evidence_sub.add_parser(
        "capture-browser", help="Capture exact-candidate screenshots with a hidden headless browser and local server"
    )
    evidence_capture.add_argument("--task", required=True)
    evidence_capture.add_argument(
        "--server-command-json", required=True, help='Explicit local server argv as JSON, e.g. ["npm","run","dev"]'
    )
    evidence_capture.add_argument("--base-url", required=True, help="Unauthenticated loopback origin served by the command")
    evidence_capture.add_argument(
        "--capture", action="append", required=True, help="Repeat NAME=WIDTHxHEIGHT:/relative-route (maximum 20)"
    )
    evidence_capture.add_argument("--browser", help="Explicit Edge, Chrome, or Chromium executable; otherwise discover an installed browser")
    evidence_capture.add_argument("--startup-timeout-seconds", type=float, default=30.0)
    evidence_capture.add_argument("--json", action="store_true")
    evidence_capture.set_defaults(func=command_evidence)
    evidence_decide = evidence_sub.add_parser(
        "decide-browser", help="Record the configured accountable approver's PASS or FAIL for the latest exact-candidate capture"
    )
    evidence_decide.add_argument("--task", required=True)
    evidence_decide.add_argument("--decision", required=True, choices=("PASS", "FAIL"))
    evidence_decide.add_argument("--reason", required=True)
    evidence_decide.add_argument("--json", action="store_true")
    evidence_decide.set_defaults(func=command_evidence)
    evidence_browser = evidence_sub.add_parser(
        "browser", help="Show verified exact-candidate browser capture paths and review status"
    )
    evidence_browser.add_argument("--task", required=True)
    evidence_browser.add_argument("--json", action="store_true")
    evidence_browser.set_defaults(func=command_evidence)
    evidence_list = evidence_sub.add_parser("list")
    evidence_list.add_argument("--json", action="store_true")
    evidence_list.set_defaults(func=command_evidence)
    ci = sub.add_parser("ci")
    ci.add_argument("--future-feature-gate", action="store_true")
    ci.add_argument("--skip-acceptance", action="store_true")
    ci.add_argument("--json", action="store_true")
    ci.set_defaults(func=command_ci)
    ci_wait = sub.add_parser("ci-wait")
    ci_wait.add_argument("status")
    ci_wait.add_argument("--elapsed-seconds", type=float, default=0)
    ci_wait.add_argument("--max-seconds", type=float, default=1800)
    ci_wait.add_argument("--json", action="store_true")
    ci_wait.set_defaults(func=command_ci_wait)
    ci_optimize = sub.add_parser(
        "ci-optimize-plan",
        help="Recommend a bounded CI batch size from explicit measurements without mutating a run",
    )
    ci_optimize.add_argument("--current-size", type=int, required=True)
    ci_optimize.add_argument("--min-size", type=int, default=1)
    ci_optimize.add_argument("--max-size", type=int, required=True)
    ci_optimize.add_argument("--queue-delay-seconds", type=float, required=True)
    ci_optimize.add_argument("--runner-utilization", type=float, required=True)
    ci_optimize.add_argument("--recent-failure-rate", type=float, required=True)
    ci_optimize.add_argument("--json", action="store_true")
    ci_optimize.set_defaults(func=command_ci_optimize_plan)
    remote_hosting = sub.add_parser(
        "remote-hosting-plan",
        help="Validate an operator-selected remote-hosting plan without starting a server",
    )
    remote_hosting.add_argument("--file", required=True, help="UTF-8 JSON security plan")
    remote_hosting.add_argument("--json", action="store_true")
    remote_hosting.set_defaults(func=command_remote_hosting_plan)
    register_autonomy_commands(sub)
    _curate_default_command_help(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    # Windows may give a console script a legacy cp1252 stream even when task
    # titles and provider output are valid Unicode.  Keep every CLI command
    # usable instead of crashing while rendering one such value.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (OSError, ValueError):
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command_catalog_json:
        print(json.dumps(_command_catalog(parser), indent=2, sort_keys=True))
        return 0
    if args.help_all:
        print(_format_command_catalog(parser))
        return 0
    if args.version:
        print(f"stagemesh {__version__}")
        for line in format_runtime(runtime_info()):
            print(line)
        return 0
    if not args.command:
        parser.error("the following arguments are required: command")
    try:
        return int(args.func(args))
    except ConfigValidationError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except TaskSourceValidationError as exc:
        print(f"task source error: {exc}", file=sys.stderr)
        return 2
    except ObjectiveValidationError as exc:
        print(f"objective error: {exc}", file=sys.stderr)
        return 2
    except StoreValidationError as exc:
        print(f"store error: {exc}", file=sys.stderr)
        return 2
    except RegistryValidationError as exc:
        print(f"registry error: {exc}", file=sys.stderr)
        return 2
    except SecurityBoundaryError as exc:
        print(f"security boundary error: {exc}", file=sys.stderr)
        return 2
    except ReleaseValidationError as exc:
        print(f"release error: {exc}", file=sys.stderr)
        return 2
    except FinalReportValidationError as exc:
        print(f"final report error: {exc}", file=sys.stderr)
        return 2
    except AcceptanceValidationError as exc:
        print(f"acceptance error: {exc}", file=sys.stderr)
        return 2
    except AcceptanceMatrixValidationError as exc:
        print(f"acceptance matrix error: {exc}", file=sys.stderr)
        return 2
    except EndToEndAcceptanceValidationError as exc:
        print(f"end-to-end acceptance error: {exc}", file=sys.stderr)
        return 2
    except CompletionAuditValidationError as exc:
        print(f"completion audit error: {exc}", file=sys.stderr)
        return 2
    except CIValidationError as exc:
        print(f"ci error: {exc}", file=sys.stderr)
        return 2
    except CIOptimizationError as exc:
        print(f"ci optimization error: {exc}", file=sys.stderr)
        return 2
    except RemoteHostingPlanError as exc:
        print(f"remote hosting plan error: {exc}", file=sys.stderr)
        return 2
    except ReleaseReadinessValidationError as exc:
        print(f"release readiness error: {exc}", file=sys.stderr)
        return 2
    except WorkQueueError as exc:
        print(f"work queue error: {exc}", file=sys.stderr)
        return 2
    except WorkTransportError as exc:
        print(f"work transport error: {exc}", file=sys.stderr)
        return 2
    except ExternalEvidenceValidationError as exc:
        print(f"external evidence error: {exc}", file=sys.stderr)
        return 2
    except RetryValidationError as exc:
        print(f"retry error: {exc}", file=sys.stderr)
        return 2
    except CapacityValidationError as exc:
        print(f"capacity error: {exc}", file=sys.stderr)
        return 2
    except CapabilityRegistryError as exc:
        print(f"capability registry error: {exc}", file=sys.stderr)
        return 2
    except SkillPackError as exc:
        print(f"skill pack error: {exc}", file=sys.stderr)
        return 2
    except AuditValidationError as exc:
        print(f"audit error: {exc}", file=sys.stderr)
        return 2
    except WorkerValidationError as exc:
        print(f"worker error: {exc}", file=sys.stderr)
        return 2
    except DemoValidationError as exc:
        print(f"demo error: {exc}", file=sys.stderr)
        return 2
    except HandoffError as exc:
        print(f"handoff error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
