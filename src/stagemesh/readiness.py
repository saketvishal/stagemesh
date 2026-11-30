"""One read-only page answering "can I trust this checkout to run work right now, and what needs a person?".

Everything here only reads: it fetches nothing from git, removes no worktree, starts no task and runs no provider. The one network
call (listing open wave PRs through `gh`) is injectable and skippable, and its failure is reported, never raised.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .baseline import resolve_integration_ref
from .capacity import CapacityKind
from .config import StageMeshConfig
from .config_migration import legacy_review_config_hint
from .diagnosis import latest_tool_failure
from .objective_roots import objective_root_reason
from .persistence import Store
from .provider_acceptance import LIVE_PASSING, live_acceptance_status
from .provider_cooldown import active_cooldowns, cooldown_parked
from .provider_pause import is_provider_paused
from .providers import adapters_from_config, stage_command_summary
from .runtime_freshness import RuntimeFreshness, check_runtime
from .survivor_wave import blocked_needs_decision, git_repo_state

PrLister = Callable[[Path], list[dict[str, Any]]]
_ACTIONABLE_SOURCE_REFUSALS = frozenset(
    {
        "source operations gate requires a non-code adapter",
        "source task permits no repository file edits",
    }
)


def gh_open_wave_prs(project: Path) -> list[dict[str, Any]]:
    """Open PRs whose head branch is a wave branch (`wave/...`). Raises when `gh` cannot answer."""
    proc = subprocess.run(
        ["gh", "pr", "list", "--state", "open", "--limit", "100", "--json", "number,title,headRefName,url,baseRefName"],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[-200:] or "gh pr list failed")
    return [pr for pr in json.loads(proc.stdout or "[]") if str(pr.get("headRefName", "")).startswith("wave/")]


def merge_order(project: Path, prs: list[dict[str, Any]], base: str = "origin/main") -> list[dict[str, Any]]:
    """Wave PRs in the order they must be merged. Wave branches are stacked: a branch carries the commits integrated before it, so
    the PR with the fewest commits ahead of the base goes first. PR number only breaks ties (it is not the stack order, because
    PRs are opened after the whole batch finished)."""

    def ahead(pr: dict[str, Any]) -> int:
        proc = subprocess.run(
            ["git", "rev-list", "--count", f"{base}..origin/{pr.get('headRefName', '')}"],
            cwd=project,
            capture_output=True,
            text=True,
            check=False,
        )
        return int(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip().isdigit() else 10**9

    return sorted(prs, key=lambda pr: (ahead(pr), int(pr.get("number", 0))))


def _runtime_block(project: Path, freshness: RuntimeFreshness, version_warning: str | None) -> dict[str, Any]:
    return {
        "stale": freshness.stale or bool(version_warning),
        "installed_cli": freshness.installed_cli,
        "source_cli": freshness.source_cli,
        "running_from": freshness.running_from,
        "running_from_source": freshness.running_from_source,
        "missing_from_installed": freshness.missing_from_installed,
        "version_warning": version_warning,
        "run_from_source": freshness.source_run,
        "reinstall": freshness.refresh_command or (f'python "{project / "scripts" / "bootstrap_stagemesh.py"}"' if version_warning else None),
        "message": freshness.message,
    }


def build_readiness(
    store: Store,
    project: Path,
    config: StageMeshConfig,
    *,
    version_warning: str | None = None,
    list_prs: PrLister | None = gh_open_wave_prs,
    runtime: RuntimeFreshness | None = None,
    strict_live: bool = False,
) -> dict[str, Any]:
    """The readiness report as plain data. `list_prs=None` skips the network lookup."""
    project = Path(project).resolve()
    attention: list[str] = []
    data: dict[str, Any] = {}

    freshness = runtime or check_runtime(project)
    data["runtime"] = _runtime_block(project, freshness, version_warning)
    authority = config.approval_authority
    data["governance"] = {
        "profile": config.governance_profile,
        "planner_provider": config.planner_provider,
        "challenger_provider": config.challenger_provider,
        "authority_id": None if authority is None else authority.authority_id,
        "approver_id": None if authority is None else authority.approver_id,
        "independent_review": config.require_independent_review,
        "delivery_mode": config.merging.mode,
    }
    if data["runtime"]["stale"]:
        attention.append("installed runtime is stale")
    migration_hint = legacy_review_config_hint(project)
    if migration_hint:
        attention.append(migration_hint)

    if list_prs is None:
        data["wave_prs"] = {"available": False, "reason": "skipped (--no-network)", "prs": []}
    else:
        try:
            data["wave_prs"] = {"available": True, "prs": merge_order(project, list_prs(project))}
            if data["wave_prs"]["prs"]:
                attention.append(f"{len(data['wave_prs']['prs'])} open wave PR(s) waiting for merge")
        except Exception as exc:  # noqa: BLE001 - an unreachable GitHub must not hide the rest of the report
            data["wave_prs"] = {"available": False, "reason": f"{type(exc).__name__}: {exc}", "prs": []}
            attention.append("GitHub access is unavailable; task sync, PR inspection, and delivery cannot be trusted")

    try:
        data["provider_stage_commands"] = {a.name: stage_command_summary(a) for a in sorted(adapters_from_config(config), key=lambda a: a.name)}
    except Exception:  # noqa: BLE001 - a broken provider config is reported by `doctor` elsewhere
        data["provider_stage_commands"] = {}
    base_ref = resolve_integration_ref(project, config.integration_ref) or ""
    census: dict[str, Any] | None = None
    if base_ref.startswith("refs/heads/"):
        try:
            census = git_repo_state(store, project, base_ref)().to_dict()
        except Exception as exc:  # noqa: BLE001
            data["census_error"] = f"{type(exc).__name__}: {exc}"
    data["main"] = None if census is None else {k: census[k] for k in ("main_ref", "main_sha", "origin_sha", "ahead", "behind", "relation")}
    data["activity"] = None if census is None else {k: census[k] for k in ("running_executions", "active_claims")}
    data["worktrees"] = (
        None
        if census is None
        else {k: census[k] for k in ("cleanable_worktrees", "done_unmerged_worktrees", "resumable_worktrees", "other_worktrees")}
    )
    if census is not None:
        if census["relation"] in ("ahead", "behind", "diverged"):
            attention.append(f"local {census['main_ref']} is {census['relation']} origin")
        if census["running_executions"] or census["active_claims"]:
            attention.append("work is in flight (running executions or active claims)")

    cooldowns = {str(item["provider"]): item for item in active_cooldowns(store, config.provider_failure_cooldown_seconds)}
    decisions = []
    source_refusals: list[dict[str, str]] = []
    parked_cooldown: list[dict[str, Any]] = []
    ledger = {"done": 0, "retired_closed": 0, "retired_operator": 0, "retired_ineligible": 0, "parked_cooldown": 0, "open": 0, "blocked": 0, "running": 0}
    live_tasks: list[dict[str, str]] = []
    tool_failures: list[dict[str, Any]] = []
    tool_failure_total = 0
    for row in store.tasks():
        status = str(row["status"])
        if status == "DONE":
            ledger["done"] += 1
            continue
        reason = ""
        if row["source"] is not None:
            reason = str(store.source_state(str(row["source"]), str(row["source_id"])).get("retirement_reason") or "")
        source_refusal = objective_root_reason(store, row)
        if not reason and row["source"] is not None and store.operator_retirement_reason(str(row["source"]), str(row["source_id"])):
            ledger["retired_operator"] += 1  # retired through the audited store path (duplicate, already satisfied): history, not work
            continue
        if reason == "source closed":  # closed upstream: history, not production work
            ledger["retired_closed"] += 1
            continue
        if reason or source_refusal is not None:
            # Open upstream but not runnable (blocked, unlabeled, or non-code)
            # is history/attention, not live coding work.
            ledger["retired_ineligible"] += 1
            if source_refusal in _ACTIONABLE_SOURCE_REFUSALS:
                source_refusals.append(
                    {
                        "task_id": str(row["id"]),
                        "title": str(row["title"]),
                        "reason": source_refusal,
                    }
                )
        elif status == "BLOCKED" and (waiting := cooldown_parked(store, str(row["id"]), cooldowns)):
            ledger["parked_cooldown"] += 1  # waiting out a long provider cooldown: not actionable until it expires
            parked_cooldown.append({"task_id": str(row["id"]), "stage": str(row["stage"]), "title": str(row["title"]), "waiting_on": waiting})
        else:
            key = {"OPEN": "open", "RUNNING": "running"}.get(status, "blocked")
            ledger[key] += 1
            live_tasks.append({"task_id": str(row["id"]), "stage": str(row["stage"]), "status": status, "title": str(row["title"])})
            failure = latest_tool_failure(store, str(row["id"]))
            if failure is not None:
                tool_failure_total += 1
                if len(tool_failures) < 20:
                    tool_failures.append({"task_id": str(row["id"]), "title": str(row["title"]), **failure})
        if status == "BLOCKED" and not (parked_cooldown and parked_cooldown[-1]["task_id"] == str(row["id"])):
            decision = blocked_needs_decision(store, str(row["id"]))
            if decision:
                decisions.append({"task_id": str(row["id"]), "title": str(row["title"]), "reason": decision})
    data["ledger"] = {**ledger, "live_tasks": live_tasks, "parked_cooldown_tasks": parked_cooldown}
    data["tool_failures"] = tool_failures
    data["tool_failures_omitted"] = max(0, tool_failure_total - len(tool_failures))
    data["needs_decision"] = decisions
    data["source_refusals"] = source_refusals
    if decisions:
        attention.append(f"{len(decisions)} task(s) need a design decision")
    if source_refusals:
        attention.append(
            f"{len(source_refusals)} source task(s) cannot run in the coding queue"
        )

    providers = []
    try:
        adapters = {adapter.name: adapter for adapter in adapters_from_config(config)}
    except Exception:  # noqa: BLE001 - a broken provider config is reported by `doctor` elsewhere
        adapters = {}
    for name in sorted(adapters) or sorted(cooldowns):
        adapter = adapters.get(name)
        capability = "code" if adapter is None or "code" in adapter.capabilities else "review"
        stage_capacity = None if adapter is None else adapter.check_stage_capacity(capability)
        live = live_acceptance_status(store, name, capability, ttl_seconds=config.live_acceptance_ttl_seconds, adapter=adapter)
        live_stages = {
            stage: live_acceptance_status(
                store, name, stage, ttl_seconds=config.live_acceptance_ttl_seconds, adapter=adapter,
            )
            for stage in ("code", "review")
            if adapter is not None and stage in adapter.capabilities
        }
        # A passing implementation check cannot hide a changed review command.
        live = next((item for item in live_stages.values() if item["state"] != LIVE_PASSING), live)
        cooldown = cooldowns.get(name)
        operator_paused = is_provider_paused(store, name)
        # Strict mode (release gating) requires a fresh passing live check; otherwise a missing one is only information.
        if strict_live and live["state"] != LIVE_PASSING:
            attention.append(f"provider {name} has no passing live acceptance check ({live['state']}); strict mode requires one")
        providers.append(
            {
                "provider": name,
                "authorized": config.authorized_providers is not None and name in config.authorized_providers,
                "denied": None if adapter is None else adapter.denied,
                "command_available": None if adapter is None else adapter.check_capacity() == CapacityKind.AVAILABLE,
                "stage_capacity": stage_capacity,
                "live_acceptance": live,
                "live_acceptance_stages": live_stages,
                "operator_pause": {"paused": operator_paused},
                "cooldown": None
                if cooldown is None
                else {"failure_class": cooldown["failure_class"], "seconds_remaining": cooldown["seconds_remaining"], "clear_command": cooldown["clear_command"]},
            }
        )
        if cooldown is not None:
            attention.append(f"provider {name} is cooling down ({cooldown['failure_class']})")
        if operator_paused:
            attention.append(f"provider {name} is paused by the operator")
        if config.authorized_providers is not None and name in config.authorized_providers:
            if adapter is None or adapter.check_capacity() != CapacityKind.AVAILABLE:
                attention.append(f"authorized provider {name} command is unavailable")
            elif stage_capacity in {CapacityKind.AUTH, CapacityKind.PERMISSION}:
                attention.append(f"authorized provider {name} requires unattended authentication or permission")
            elif adapter.denied:
                attention.append(f"authorized provider {name} is unavailable ({adapter.denied})")
    data["providers"] = providers
    data["strict_live"] = strict_live
    from .window_journal import last_window

    window = last_window(store)
    data["window"] = window
    if window is not None and window["state"] == "interrupted":
        attention.append(f"run-window {window['window_id']} was interrupted (started, never finished)")
    data["live_acceptance_ttl_seconds"] = config.live_acceptance_ttl_seconds
    data["attention"] = attention
    data["verdict"] = "attention" if attention else "ready"
    return data


def format_provider_health(item: dict[str, Any]) -> str:
    """Translate provider diagnostics into an operator-facing state and next action."""
    name = str(item["provider"])
    if not item.get("authorized"):
        return f"{name}: installed but not active for unattended work; next: run `stagemesh init` and choose agents"
    if item.get("command_available") is False:
        return f"{name}: active, but its command was not found; next: install or repair the {name} CLI, then rerun `stagemesh init`"
    if item.get("stage_capacity") == CapacityKind.PERMISSION:
        if name.casefold() == "agy":
            return (
                "agy: installed and active, but unattended file access is not configured; next: set an explicit "
                "project-scoped AGY --settings permissions file (StageMesh will not use the dangerous bypass)"
            )
        return f"{name}: active, but unattended permissions are not configured"
    if item.get("denied"):
        return f"{name}: active but unavailable ({item['denied']})"
    if item.get("operator_pause", {}).get("paused"):
        return f"{name}: paused by operator; resume: `stagemesh provider resume {name}`"
    cooldown = item.get("cooldown")
    if cooldown is not None:
        return (
            f"{name}: temporarily paused after {cooldown['failure_class']}; "
            f"retry in {cooldown['seconds_remaining']}s or run `{cooldown['clear_command']}` after fixing the cause"
        )
    live = item["live_acceptance"]
    state = live["state"]
    if state == LIVE_PASSING:
        age = "" if live["age_seconds"] is None else f"; verified {live['age_seconds'] / 3600:.1f}h ago"
        return f"{name}: ready{age}"
    if state == "missing":
        return f"{name}: active and command found; first real task will verify sign-in and execution"
    reason = str(live.get("reason") or state).split(": ", 1)[-1]
    if state == "stale":
        return f"{name}: active; previous live trial expired and will be repeated ({reason})"
    return f"{name}: active but its last live trial failed ({reason})"


def _duration(seconds: int) -> str:
    hours, rest = divmod(int(seconds), 3600)
    return f"{hours}h{rest // 60:02d}m" if hours else f"{rest // 60}m{rest % 60:02d}s"


def format_readiness(data: dict[str, Any]) -> list[str]:
    runtime = data["runtime"]
    lines = [f"operational readiness: {data['verdict'].upper()}"]
    lines += [f"  needs attention: {item}" for item in data["attention"]]
    lines.append(f"runtime: {'STALE' if runtime['stale'] else 'current'}")
    lines.append(f"  installed command: {runtime['installed_cli'] or 'not found'}")
    lines.append(f"  source command:    {runtime['source_cli'] or 'not found'} (this process runs from {runtime['running_from']})")
    governance = data.get("governance", {})
    if governance.get("profile"):
        lines.append(
            "governance: "
            f"{governance['profile']}; planner {governance['planner_provider']}; "
            f"challenger {governance['challenger_provider']}; "
            f"approval {governance['approver_id']} via {governance['authority_id']}; "
            f"delivery {governance['delivery_mode']}"
        )
    if runtime["missing_from_installed"]:
        lines.append(f"  missing from installed: {', '.join(runtime['missing_from_installed'])}")
    if runtime["version_warning"]:
        lines.append(f"  {runtime['version_warning']}")
    if runtime["stale"]:
        lines.append(f"  run from source now: {runtime['run_from_source']} <command> ...")
        if runtime["reinstall"]:
            lines.append(f"  reinstall (not done automatically): {runtime['reinstall']}")
    if data.get("provider_stage_commands"):
        lines.append("provider commands (one logical provider; a stage override only changes what runs for that stage):")
        for name, stages in data["provider_stage_commands"].items():
            detail = "; ".join(
                f"{stage} {info['executable']} [{info['source']}{'' if info['available'] else ', NOT FOUND'}]" for stage, info in stages.items()
            )
            lines.append(f"  {name}: {detail}")
    window = data.get("window")
    if window is None:
        lines.append("last run-window: none")
    elif window["state"] == "interrupted":
        lines.append(
            f"last run-window {window['window_id']}: INTERRUPTED (started {window['age_seconds'] / 3600:.1f}h ago, never finished). "
            "Rerun `stagemesh run-window`: its preflight recovers dead executions and refuses, with the exact command, on any it cannot prove dead"
        )
    elif window["state"] == "refused":
        lines.append(f"last run-window {window['window_id']}: refused to start - {window.get('stop_reason')}")
    else:
        counts = ", ".join(f"{n} {k}" for k, n in sorted((window.get("counts") or {}).items())) or "no tasks"
        stop = window.get("stop_reason") or ("time budget reached" if window.get("time_limit_reached") else "ran to completion")
        lines.append(f"last run-window {window['window_id']}: {'ok' if window.get('ok') else 'STOPPED'} ({counts}); {stop}; report {window.get('report')}")
    prs = data["wave_prs"]
    if not prs["available"]:
        lines.append(f"open wave PRs: not checked ({prs['reason']})")
    elif not prs["prs"]:
        lines.append("open wave PRs: none")
    else:
        lines.append(f"open wave PRs: {len(prs['prs'])} (merge in this order: each branch carries the ones before it)")
        lines += [f"  {i}. #{pr['number']} {pr['headRefName']}: {pr['title']} {pr['url']}" for i, pr in enumerate(prs["prs"], 1)]
    main = data["main"]
    if main is None:
        lines.append(f"local main: not checked ({data.get('census_error') or 'the integration ref is not a local branch'})")
    else:
        lines.append(
            f"local main: {main['main_ref']} {(main['main_sha'] or '-')[:7]} vs origin {(main['origin_sha'] or '-')[:7]}: "
            f"{main['relation']} (ahead {main['ahead']}, behind {main['behind']})"
        )
        lines.append(f"running executions: {data['activity']['running_executions']}; active claims: {data['activity']['active_claims']}")
        wt = data["worktrees"]
        lines.append(
            f"worktrees: cleanable {wt['cleanable_worktrees']}; done but not in main yet {wt['done_unmerged_worktrees']}; "
            f"resumable {wt['resumable_worktrees']}; other {wt['other_worktrees']} "
            "(doctor cleans nothing; preview with `stagemesh worktrees sweep --dry-run`)"
        )
    ledger = data["ledger"]
    lines.append(
        f"ledger: {ledger['done']} done; {ledger['retired_closed']} retired (source closed); "
        f"{ledger['retired_ineligible']} parked (open upstream but not runnable); "
        f"{ledger['retired_operator']} retired (audited, not work); "
        f"{ledger['parked_cooldown']} parked: provider cooldown; "
        f"{ledger['open']} open, {ledger['blocked']} blocked, {ledger['running']} running = real work"
    )
    lines += [f"  {t['task_id']} {t['stage']}/{t['status']}: {t['title']}" for t in ledger["live_tasks"]]
    tool_failures = data.get("tool_failures") or []
    if tool_failures:
        lines.append("tool failures on live tasks:")
        lines += [
            f"  {item['task_id']} {item['kind']} ({item['status']}): {item['next_action']}"
            for item in tool_failures
        ]
        if data.get("tool_failures_omitted"):
            lines.append(f"  ... {data['tool_failures_omitted']} additional live-task failure(s) omitted")
    else:
        lines.append("tool failures on live tasks: none")
    for t in ledger.get("parked_cooldown_tasks", []):
        waits = ", ".join(f"{w['provider']} {_duration(w['seconds_remaining'])} left ({w['failure_class']})" for w in t["waiting_on"])
        lines.append(f"  parked: provider cooldown - {t['task_id']} {t['stage']}/BLOCKED: {t['title']} (waiting on {waits})")
    if data.get("source_refusals"):
        lines.append("source tasks outside the coding queue:")
        lines += [
            f"  {item['task_id']} {item['title']}: {item['reason']}"
            for item in data["source_refusals"]
        ]
    if data["needs_decision"]:
        lines.append("tasks needing a design decision:")
        lines += [f"  {item['task_id']} {item['title']}: {item['reason']}" for item in data["needs_decision"]]
    else:
        lines.append("tasks needing a design decision: none")
    lines.append(
        f"provider live checks: {'REQUIRED (strict)' if data['strict_live'] else 'informational'}; "
        f"a passing check stays fresh for {data['live_acceptance_ttl_seconds'] / 86400:g} days (routing.live_acceptance_ttl_seconds)"
    )
    for item in data["providers"]:
        lines.append("provider " + format_provider_health(item))
    return lines
