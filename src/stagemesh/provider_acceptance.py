from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .capacity import CapacityKind, CapacityRegistry
from .concurrency import IntegrationLock, IntegrationLockTimeout
from .domain import ExecutionStatus, Stage
from .execution import PROVIDER_TIMEOUT, ExecutionResult, kill_active_provider_processes
from .git import GitError, GitWorkspace
from .persistence import Store
from .provider_cooldown import DEFAULT_FAILURE_COOLDOWN_SECONDS, DEFAULT_QUOTA_COOLDOWN_SECONDS
from .provider_pause import is_provider_paused
from .provider_readiness_time import valid_acceptance_time
from .providers import _setup_executable_digest, record_provider_capacity
from .review import (
    VERDICT_FAIL_WITH_FINDINGS,
    VERDICT_PASS,
    classify_review_response,
    parse_review_response,
)
from .routing import Provider, Router

LIVE_PROVIDER_ACCEPTANCE_EVENT = "provider.live_acceptance"
PROVIDER_QUALIFICATION_COMMAND_CHANGED = "provider_qualification_command_changed"
_REVIEW_PROBE_FILE = "provider-smoke-review.txt"
DEFAULT_LIVE_SMOKE_TIMEOUT_SECONDS = 180.0
DEFAULT_LIVE_ACCEPTANCE_TTL_SECONDS = 7 * 24 * 60 * 60  # same default as config.DEFAULT_LIVE_ACCEPTANCE_TTL_SECONDS


def provider_smoke_timeout_seconds(configured: float | None = None) -> float:
    """Wall-clock limit per smoke stage: explicit value, environment override, or 180s."""
    if configured is not None and configured > 0:
        return float(configured)
    try:
        value = float(os.environ.get("STAGEMESH_PROVIDER_SMOKE_TIMEOUT_SECONDS", ""))
    except (ValueError, TypeError):
        return DEFAULT_LIVE_SMOKE_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_LIVE_SMOKE_TIMEOUT_SECONDS


@dataclass(frozen=True)
class ProviderAcceptanceResult:
    status: str
    chosen_provider: str | None
    execution_status: str
    capacity_failure_isolated: bool
    single_agent_provider: str | None
    review_provider: str | None


@dataclass(frozen=True)
class DryRunProviderAdapter:
    name: str
    capacity: str = CapacityKind.AVAILABLE
    capabilities: frozenset[str] = frozenset({"code"})

    def check_capacity(self) -> str:
        return self.capacity

    def execute(self, store: Store, task_id: str, claim_id: str | None, project: Path) -> ExecutionResult:
        if self.capacity != CapacityKind.AVAILABLE:
            return ExecutionResult(ExecutionStatus.FAILED, capacity_failure=True)
        return ExecutionResult(ExecutionStatus.SUCCEEDED)


@dataclass(frozen=True)
class LiveProviderSmokeResult:
    status: str
    provider: str
    execution_status: str
    candidate_sha: str | None
    file_ok: bool
    implementation_checked: bool
    review_checked: bool
    implementation_ready: bool
    review_ready: bool
    review_json_ok: bool
    failure_reason: str | None
    timed_out: bool = False
    timeout_seconds: float | None = None
    command_fingerprints: dict[str, str] = field(default_factory=dict)
    model_command_fingerprints: dict[str, dict[str, str]] = field(default_factory=dict)

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": self.status,
            "provider": self.provider,
            "execution_status": str(self.execution_status),
            "candidate_sha": self.candidate_sha,
            "file_ok": self.file_ok,
            "implementation_checked": self.implementation_checked,
            "review_checked": self.review_checked,
            "implementation_ready": self.implementation_ready,
            "review_ready": self.review_ready,
            "review_json_ok": self.review_json_ok,
            "failure_reason": self.failure_reason,
            "timed_out": self.timed_out,
            "timeout_seconds": self.timeout_seconds,
            "checked_at": time.time(),
            "command_fingerprints": dict(self.command_fingerprints),
        }
        if self.model_command_fingerprints:
            payload["model_command_fingerprints"] = {
                cap: dict(models) for cap, models in self.model_command_fingerprints.items() if models
            }
        return payload


@dataclass(frozen=True)
class _ProviderCommandIdentity:
    fingerprint: str
    executable: str
    launch_executable: str
    linux_script_interpreter: str | None


def provider_command_fingerprint(adapter: object, capability: str, *, launch_cwd: Path | None = None) -> str | None:
    """Bind readiness to exact stage argv, launch path, and executable bytes."""
    identity = _provider_command_identity(adapter, capability, launch_cwd)
    return None if identity is None else identity.fingerprint


def _provider_command_identity(adapter: object, capability: str, launch_cwd: Path | None) -> _ProviderCommandIdentity | None:
    command_for = getattr(adapter, "command_for", None)
    command = command_for(capability) if callable(command_for) else getattr(adapter, "command", None)
    if not isinstance(command, (tuple, list)) or not command or not command[0] or not all(
        isinstance(part, str) for part in command
    ):
        return None
    executable = _dispatch_executable(command[0], launch_cwd)
    if executable is None:
        return None
    launch_path = str(Path(executable).absolute())
    try:
        target = Path(launch_path).resolve(strict=True)
        if not target.is_file():
            return None
        interpreter = _linux_direct_script_interpreter(target) if sys.platform == "linux" else None
        executable_digest = _setup_executable_digest(target).hex()
        interpreter_digest = _setup_executable_digest(interpreter).hex() if interpreter is not None else None
        if Path(launch_path).resolve(strict=True) != target:
            return None
        if sys.platform == "linux" and _linux_direct_script_interpreter(target) != interpreter:
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    resolved = str(target)
    # Older fingerprints deliberately require requalification; never upgrade a PASS.
    identity: dict[str, object] = {"version": 3, "capability": capability, "argv": list(command),
                "executable": resolved, "launch_executable": launch_path, "executable_sha256": executable_digest}
    if interpreter is not None:
        identity["linux_script_interpreter"] = str(interpreter)
        identity["linux_script_interpreter_sha256"] = interpreter_digest
    fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return _ProviderCommandIdentity(fingerprint, resolved, launch_path, str(interpreter) if interpreter is not None else None)


def _linux_direct_script_interpreter(path: Path) -> Path | None:
    """Resolve the kernel image for a bounded, direct Linux shebang."""
    with path.open("rb") as stream:
        header = stream.read(256)
    if not header.startswith(b"#!"):
        return None
    line, newline, _ = header[2:].partition(b"\n")
    fields = re.split(rb"[ \t\x00]", line.lstrip(b" \t"), maxsplit=1)
    if not fields[0].startswith(b"/") or (len(header) == 256 and not newline and len(fields) == 1):
        raise ValueError("Linux script interpreter identity unavailable")
    interpreter = Path(os.fsdecode(fields[0])).resolve(strict=True)
    if not interpreter.is_file() or not os.access(interpreter, os.X_OK):
        raise ValueError("Linux script interpreter identity unavailable")
    with interpreter.open("rb") as stream:
        if stream.read(2) == b"#!":
            raise ValueError("nested Linux script interpreter identity unavailable")
    return interpreter


def _dispatch_executable(token: str, launch_cwd: Path | None) -> str | None:
    if launch_cwd is None or Path(token).is_absolute():
        return shutil.which(token)
    if Path(token).drive:
        return None
    if not launch_cwd.is_absolute() or not launch_cwd.is_dir():
        return None
    if os.path.dirname(token):
        return shutil.which(str(launch_cwd / token))
    directories = ([launch_cwd] if os.name == "nt" else []) + [
        Path(entry) if Path(entry).is_absolute() else launch_cwd / entry for entry in os.get_exec_path()
    ]
    for directory in directories:
        found = shutil.which(str(directory / token))
        if found is not None:
            return found
    return None


def _saved_command_fingerprint(payload: dict[str, Any], adapter: object, capability: str) -> str | None:
    configured_models = _configured_smoke_models(adapter, capability)
    requested_model_fn = getattr(adapter, "requested_model_for", None)
    requested_model = requested_model_fn(capability) if callable(requested_model_fn) else None
    if isinstance(requested_model, str) and requested_model.strip() in configured_models:
        model_fps = payload.get("model_command_fingerprints")
        if not isinstance(model_fps, dict):
            return None
        cap_fps = model_fps.get(capability)
        if not isinstance(cap_fps, dict):
            return None
        saved_model_fp = cap_fps.get(requested_model.strip())
        return saved_model_fp if isinstance(saved_model_fp, str) else None
    fingerprints = payload.get("command_fingerprints")
    if isinstance(fingerprints, dict):
        saved = fingerprints.get(capability)
        if isinstance(saved, str):
            return saved
    return None


def _configured_smoke_models(adapter: object, capability: str) -> list[str]:
    models: list[str] = []
    for item in getattr(adapter, "models", ()) or ():
        if isinstance(item, str) and item.strip() and item.strip() not in models:
            models.append(item.strip())
    role_keys = (
        ("IMPLEMENT",)
        if capability == "code"
        else ("REVIEW", "REVIEW_NORMAL", "REVIEW_ADVERSE", "PLANNER", "CHALLENGER")
    )
    for role_name, entries in getattr(adapter, "role_models", ()) or ():
        if str(role_name).strip().upper() in role_keys:
            for item in entries or ():
                if isinstance(item, str) and item.strip() and item.strip() not in models:
                    models.append(item.strip())
    return models


def _smoke_command_fingerprints(adapter: object) -> dict[str, str]:
    return {capability: fingerprint for capability in ("code", "review")
            if (fingerprint := provider_command_fingerprint(adapter, capability)) is not None}


def require_dispatch_readiness(
    store: Store, provider: str, capability: str, *, adapter: object,
    ttl_seconds: float | None = None, launch_cwd: Path | None = None,
) -> dict[str, Any]:
    """Read exact existing stage evidence; never probe or infer live readiness."""
    from .provider_operations import OperationRefusal

    if capability not in {"code", "review"} or getattr(adapter, "name", None) != provider:
        raise OperationRefusal("provider_qualification_identity_invalid")
    payload = _dispatch_acceptance_payload(store, provider)
    if payload is None:
        raise OperationRefusal("provider_qualification_missing")
    boolean_fields = ("file_ok", "implementation_checked", "review_checked", "implementation_ready",
                      "review_ready", "review_json_ok", "timed_out")
    if (any(type(payload.get(key)) is not bool for key in boolean_fields)
            or not isinstance(payload.get("status"), str)
            or payload.get("status") not in {"PASS", "FAIL"}
            or not isinstance(payload.get("execution_status"), str)
            or payload.get("execution_status") not in {"SUCCEEDED", "FAILED"}
            or not (payload.get("failure_reason") is None or isinstance(payload.get("failure_reason"), str))
            or payload.get("timed_out") is not False
            or payload.get("failure_reason") == "provider_smoke_cancelled"):
        raise OperationRefusal("provider_qualification_invalid")
    prefix = "implementation" if capability == "code" else "review"
    if (payload[f"{prefix}_checked"] is not True or payload[f"{prefix}_ready"] is not True
            or payload["file_ok" if capability == "code" else "review_json_ok"] is not True):
        raise OperationRefusal("provider_qualification_stage_unproven")
    ttl = DEFAULT_LIVE_ACCEPTANCE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    now = time.time()
    try:
        valid_ttl = not isinstance(ttl, bool) and isinstance(ttl, (int, float)) and math.isfinite(ttl) and ttl > 0
    except OverflowError:
        valid_ttl = False
    if not valid_ttl or _live_acceptance_is_stale(payload, now=now, ttl_seconds=ttl):
        raise OperationRefusal("provider_qualification_stale")
    identity = _provider_command_identity(adapter, capability, launch_cwd)
    saved = _saved_command_fingerprint(payload, adapter, capability)
    if identity is None or not isinstance(saved, str) or len(saved) != 64 or saved != identity.fingerprint:
        raise OperationRefusal(PROVIDER_QUALIFICATION_COMMAND_CHANGED)
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise OperationRefusal("provider_qualification_invalid") from exc
    result = {"version": 1, "provider": provider, "capability": capability,
              "command_fingerprint": identity.fingerprint, "acceptance_digest": hashlib.sha256(encoded.encode()).hexdigest(),
              "executable": identity.executable, "launch_executable": identity.launch_executable,
              "checked_at": payload["checked_at"], "qualified_at": now, "ttl_seconds": ttl,
              "status": "PASS", "permission": "NOT_VERIFIED", "session": "NOT_VERIFIED", "usage": "NOT_VERIFIED"}
    if identity.linux_script_interpreter is not None:
        result["linux_script_interpreter"] = identity.linux_script_interpreter
    return result


def _dispatch_acceptance_payload(store: Store, provider: str) -> dict[str, Any] | None:
    from .provider_operations import OperationRefusal, _unique

    rows = store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type=? ORDER BY created_at DESC, rowid DESC",
        (LIVE_PROVIDER_ACCEPTANCE_EVENT,),
    )
    for row in rows:
        try:
            payload = json.loads(row["payload"], object_pairs_hook=_unique)
        except (TypeError, ValueError, OperationRefusal) as exc:
            # A damaged newest record cannot silently reveal an older success.
            raise OperationRefusal("provider_qualification_invalid") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("provider"), str):
            raise OperationRefusal("provider_qualification_invalid")
        if payload["provider"].casefold() == provider.casefold():
            return payload
    return None


def record_dispatch_qualification(
    store: Store, intent: Any, *, adapter: object, capability: str,
    ttl_seconds: float | None = None, launch_cwd: Path | None = None,
) -> dict[str, Any]:
    """Revalidate and bind readiness to a durable, still-unstarted operation intent."""
    from . import provider_operations as operations
    from .review_identity import command_digest, require_independent_implementation_lineage

    with store.conn.atomic():
        history = operations._history(store)
        reserved = operations._intent(history, intent)
        role = reserved["inputs"]["role"]
        expected = "code" if role == "IMPLEMENT" else "review" if role in {"REVIEW_NORMAL", "REVIEW_ADVERSE"} else None
        if capability != expected or any(row.get("intent_digest") == intent.intent_digest for row in history):
            raise operations.OperationRefusal("provider_qualification_intent_invalid")
        provider = reserved["command"]["provider"]
        proof = require_dispatch_readiness(store, provider, capability, adapter=adapter,
                                          ttl_seconds=ttl_seconds, launch_cwd=launch_cwd)
        command_for = getattr(adapter, "command_for", None)
        command = command_for(capability) if callable(command_for) else getattr(adapter, "command", ())
        if command_digest(command) != reserved["command"]["command_digest"]:
            raise operations.OperationRefusal(PROVIDER_QUALIFICATION_COMMAND_CHANGED)
        independence = None
        if capability == "review":
            independence = require_independent_implementation_lineage(
                store, reserved["task_id"], reserved["inputs"]["candidate_sha"], reserved["command"],
                executable=proof.get("executable"), launch_executable=proof.get("launch_executable"),
                linux_script_interpreter=proof.get("linux_script_interpreter"), require_executable=True,
            )
        payload = {**proof, "task_id": reserved["task_id"], "inputs": reserved["inputs"],
                   "intent_digest": intent.intent_digest, "execution_id": intent.execution_id,
                   "operation_digest": intent.operation_digest, "command": reserved["command"],
                   "implementation_identity": independence}
        payload["receipt_digest"] = operations._digest(payload)
        store.add_audit_event("provider.dispatch_qualification", payload)
        return payload


def run_provider_acceptance(store: Store, project: Path) -> ProviderAcceptanceResult:
    primary = DryRunProviderAdapter("primary", CapacityKind.CAPACITY)
    secondary = DryRunProviderAdapter("secondary", CapacityKind.AVAILABLE)
    registry = CapacityRegistry()
    record_provider_capacity(registry, [primary, secondary])
    chosen_name = registry.choose_primary_secondary(primary.name, secondary.name)
    router = Router(
        [
            Provider(primary.name, primary.capabilities, registry.get(primary.name).usable, priority=1),
            Provider(secondary.name, secondary.capabilities, registry.get(secondary.name).usable, priority=2),
        ]
    )
    chosen = router.choose("code")
    staged_router = Router(
        [
            Provider("implementer", frozenset({"code"}), True, priority=1),
            Provider("reviewer", frozenset({"review"}), True, priority=2),
        ],
        stage_routes={str(Stage.IMPLEMENT): "implementer", str(Stage.REVIEW): "reviewer"},
    )
    single_router = Router(
        [
            Provider("solo", frozenset({"code", "review"}), True, priority=1),
            Provider("other", frozenset({"code", "review"}), True, priority=2),
        ],
        mode="SINGLE_AGENT",
        single_agent_provider="solo",
    )
    review_provider = staged_router.choose_for_stage(Stage.REVIEW, "review")
    single_provider = single_router.choose_for_stage(Stage.REVIEW, "review")
    task_id = store.upsert_task("provider acceptance", source="provider-acceptance", source_id="provider-acceptance")
    try:
        primary_result = primary.execute(store, task_id, None, project)
        secondary_result = secondary.execute(store, task_id, None, project)
        isolated = primary_result.capacity_failure and secondary_result.status is ExecutionStatus.SUCCEEDED
        routing_ok = (
            review_provider is not None
            and review_provider.name == "reviewer"
            and single_provider is not None
            and single_provider.name == "solo"
        )
        status = "PASS" if chosen and chosen.name == chosen_name == "secondary" and isolated and routing_ok else "FAIL"
        return ProviderAcceptanceResult(
            status,
            chosen.name if chosen else None,
            secondary_result.status,
            isolated,
            single_provider.name if single_provider else None,
            review_provider.name if review_provider else None,
        )
    finally:
        # This row exists only to bind deterministic acceptance executions. It
        # is not project work and must never leak into a later queue run.
        store.advance_task(task_id, Stage.DONE)


def run_live_provider_smoke(
    adapter,
    *,
    timeout_seconds: float | None = None,
    keep_temp: bool = False,
    should_stop: Callable[[], bool] = lambda: False,
    is_paused: Callable[[], bool] = lambda: False,
) -> LiveProviderSmokeResult:
    """Run one configured provider against a throwaway repository, but only a provider the real project authorized.

    The smoke project is a temp directory without the real project's allowlist, so an adapter that was built as authorized
    carries that decision in; one built as denied stays denied (its own check fires inside execute/review_candidate).
    """
    from . import provider_authorization

    def run_smoke() -> LiveProviderSmokeResult:
        return _run_live_provider_smoke(
            adapter, timeout_seconds=timeout_seconds, keep_temp=keep_temp,
            should_stop=should_stop, is_paused=is_paused,
        )

    before = _smoke_command_fingerprints(adapter)
    if getattr(adapter, "denied", None):
        result = run_smoke()
    else:
        with provider_authorization.pre_authorized([adapter.name]):
            result = run_smoke()
    after = _smoke_command_fingerprints(adapter)
    stable = {capability: fingerprint for capability, fingerprint in before.items()
              if after.get(capability) == fingerprint}
    model_stable: dict[str, dict[str, str]] = {}
    with_model = getattr(adapter, "with_model", None)
    if result.failure_reason not in {"provider_smoke_cancelled", "provider_smoke_paused"} and callable(with_model):
        for capability in ("code", "review"):
            if capability not in getattr(adapter, "capabilities", ()):
                continue
            base_stage_ok = (
                result.implementation_ready and result.file_ok
                if capability == "code"
                else result.review_ready and result.review_json_ok
            )
            if not base_stage_ok:
                continue
            base_requested_fn = getattr(adapter, "requested_model_for", None)
            base_requested = base_requested_fn(capability) if callable(base_requested_fn) else None
            for model in _configured_smoke_models(adapter, capability):
                variant = adapter if base_requested == model else with_model(model, capability)
                try:
                    variant = replace(variant, capabilities=(capability,))
                except TypeError:
                    pass
                requested_fn = getattr(variant, "requested_model_for", None)
                if not callable(requested_fn) or requested_fn(capability) != model:
                    continue
                m_before = provider_command_fingerprint(variant, capability)
                if m_before is None:
                    continue
                if getattr(variant, "denied", None):
                    m_result = _run_live_provider_smoke(
                        variant, timeout_seconds=timeout_seconds, keep_temp=keep_temp,
                        should_stop=should_stop, is_paused=is_paused,
                    )
                else:
                    with provider_authorization.pre_authorized([variant.name]):
                        m_result = _run_live_provider_smoke(
                            variant, timeout_seconds=timeout_seconds, keep_temp=keep_temp,
                            should_stop=should_stop, is_paused=is_paused,
                        )
                if m_result.failure_reason in {"provider_smoke_cancelled", "provider_smoke_paused"}:
                    return replace(m_result, command_fingerprints={}, model_command_fingerprints={})
                m_after = provider_command_fingerprint(variant, capability)
                stage_ok = (
                    m_result.implementation_ready and m_result.file_ok
                    if capability == "code"
                    else m_result.review_ready and m_result.review_json_ok
                )
                if m_result.status == "PASS" and stage_ok and m_after == m_before:
                    model_stable.setdefault(capability, {})[model] = m_before
    return replace(result, command_fingerprints=stable, model_command_fingerprints=model_stable)


def _smoke_capacity(adapter: Any) -> str:
    """Check the commands the smoke will run before starting either stage."""
    stages = [stage for stage in ("code", "review") if stage in adapter.capabilities]
    check_stage = getattr(adapter, "check_stage_capacity", None)
    if not stages or not callable(check_stage):
        return adapter.check_capacity()
    for stage in stages:
        capacity = check_stage(stage)
        if capacity != CapacityKind.AVAILABLE:
            return capacity
    return CapacityKind.AVAILABLE


def _run_live_provider_smoke(
    adapter,
    *,
    timeout_seconds: float | None = None,
    keep_temp: bool = False,
    should_stop: Callable[[], bool] = lambda: False,
    is_paused: Callable[[], bool] = lambda: False,
) -> LiveProviderSmokeResult:
    """Run one configured provider against a throwaway fixture repository."""
    import dataclasses

    effective_timeout = provider_smoke_timeout_seconds(
        timeout_seconds if timeout_seconds is not None else getattr(adapter, "timeout_seconds", None)
    )
    if dataclasses.is_dataclass(adapter) and hasattr(adapter, "timeout_seconds"):
        adapter = dataclasses.replace(adapter, timeout_seconds=effective_timeout)
    elif hasattr(adapter, "timeout_seconds"):
        try:
            adapter.timeout_seconds = effective_timeout
        except (AttributeError, TypeError):
            pass

    if (capacity := _smoke_capacity(adapter)) != CapacityKind.AVAILABLE:
        reason = "provider_permission_denied" if capacity == CapacityKind.PERMISSION else "provider_unavailable"
        return LiveProviderSmokeResult(
            "FAIL",
            adapter.name,
            ExecutionStatus.FAILED,
            None,
            False,
            False,
            False,
            False,
            False,
            False,
            reason,
            timed_out=False,
            timeout_seconds=effective_timeout,
        )
    temp = tempfile.TemporaryDirectory(prefix="stagemesh-provider-smoke-", ignore_cleanup_errors=True)
    project = Path(temp.name)
    try:
        review_probe = None
        if adapter.name.casefold() == "codex" and "review" in adapter.capabilities:
            review_probe = secrets.token_hex(16)
            (project / _REVIEW_PROBE_FILE).write_text(review_probe + "\n", encoding="utf-8")
        _prepare_smoke_project(project)
        store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
        store.migrate()
        result = ExecutionResult(ExecutionStatus.SUCCEEDED)
        candidate_sha: str | None = None
        file_ok = "code" not in adapter.capabilities
        implementation_checked = False
        review_checked = False
        implementation_ready = "code" not in adapter.capabilities
        review_ready = "review" not in adapter.capabilities
        review_json_ok = False
        failure_reason: str | None = None
        timed_out = False

        def interruption() -> LiveProviderSmokeResult | None:
            if should_stop():
                reason = "provider_smoke_cancelled"
            elif is_paused():
                reason = "provider_smoke_paused"
            else:
                return None
            return LiveProviderSmokeResult(
                "FAIL", adapter.name, ExecutionStatus.FAILED, candidate_sha,
                file_ok, implementation_checked, False, implementation_ready,
                False, False, reason,
            )

        try:
            if "code" in adapter.capabilities:
                task_id = store.upsert_task(
                    "Change provider-smoke.txt so it contains exactly: after",
                    source="provider-smoke",
                    source_id="provider-smoke",
                )
                if (interrupted := interruption()) is not None:
                    return interrupted
                implementation_checked = True
                try:
                    result = adapter.execute(store, task_id, None, project)
                except (subprocess.TimeoutExpired, TimeoutError):
                    kill_active_provider_processes()
                    result = ExecutionResult(ExecutionStatus.FAILED, failure_reason=PROVIDER_TIMEOUT)
                    timed_out = True
                except GitError as exc:
                    result = ExecutionResult(
                        ExecutionStatus.FAILED,
                        failure_reason=_provider_smoke_git_failure_reason(exc),
                    )

                if result.failure_reason == PROVIDER_TIMEOUT or (
                    result.status is ExecutionStatus.FAILED and "timeout" in str(result.failure_reason or "").lower()
                ):
                    timed_out = True
                    failure_reason = PROVIDER_TIMEOUT
                    implementation_ready = False
                else:
                    # The provider writes inside the task worktree; verify the candidate tree instead of the disposable checkout path.
                    candidate = store.latest_candidate(task_id)
                    candidate_sha = str(candidate["sha"]) if candidate is not None else None
                    content = _candidate_file(project, candidate_sha, "provider-smoke.txt") if candidate_sha else None
                    file_ok = content is not None and content.strip() == "after"
                    implementation_ready = result.status is ExecutionStatus.SUCCEEDED and file_ok
                    if not implementation_ready and failure_reason is None:
                        failure_reason = result.failure_reason
            if (interrupted := interruption()) is not None:
                return interrupted
            if "review" in adapter.capabilities:
                if candidate_sha is None:
                    candidate_sha = _manual_review_candidate(project)
                    if (interrupted := interruption()) is not None:
                        return interrupted
                review_checked = True
                prompt = (
                    "Review candidate for StageMesh provider acceptance. Reply with one JSON verdict: "
                    '{"decision":"PASS"} or {"decision":"FAIL_WITH_FINDINGS","findings":[{"severity":"error","message":"concrete defect"}]}. '
                )
                if review_probe is not None:
                    prompt += (
                        f"Read {_REVIEW_PROBE_FILE} in the review checkout using a read-only file inspection tool. "
                        "Include its exact value in the JSON string field review_probe. "
                        'If you cannot read the file, return {"decision":"REVIEW_INCOMPLETE","reason":"the file-read error"}. '
                        "Include the tool error and its numeric error code when available."
                    )
                try:
                    response = adapter.review_candidate(prompt, project, candidate_sha)
                except (subprocess.TimeoutExpired, TimeoutError):
                    kill_active_provider_processes()
                    response = json.dumps({"decision": "INFRASTRUCTURE_FAILURE", "reason": PROVIDER_TIMEOUT})
                    timed_out = True

                verdict = classify_review_response(response)
                if (
                    verdict.reason == PROVIDER_TIMEOUT
                    or (verdict.provider_failure and "timeout" in str(verdict.reason or "").lower())
                ):
                    timed_out = True
                    review_json_ok = False
                    review_ready = False
                    if failure_reason is None:
                        failure_reason = PROVIDER_TIMEOUT
                else:
                    review_json_ok = verdict.kind in {VERDICT_PASS, VERDICT_FAIL_WITH_FINDINGS}
                    review_ready = review_json_ok
                    if not review_ready and failure_reason is None:
                        failure_reason = verdict.reason or "invalid_review_json"
                    if review_ready and review_probe is not None:
                        answer = parse_review_response(response)
                        probe_value = answer.get("review_probe") if answer is not None else None
                        review_ready = isinstance(probe_value, str) and probe_value.strip() == review_probe
                        if not review_ready and failure_reason is None:
                            failure_reason = "review_workspace_read_unverified"
        finally:
            store.close()
        status = "PASS" if implementation_ready and review_ready and not timed_out else "FAIL"
        execution_status = (
            ExecutionStatus.FAILED
            if (timed_out or result.status is not ExecutionStatus.SUCCEEDED or status != "PASS")
            else ExecutionStatus.SUCCEEDED
        )
        return LiveProviderSmokeResult(
            status,
            adapter.name,
            execution_status,
            candidate_sha,
            file_ok,
            implementation_checked,
            review_checked,
            implementation_ready,
            review_ready,
            review_json_ok,
            failure_reason,
            timed_out=timed_out,
            timeout_seconds=effective_timeout,
        )
    finally:
        if keep_temp:
            temp._finalizer.detach()
        else:
            temp.cleanup()


def record_live_provider_acceptance(store: Store, result: LiveProviderSmokeResult) -> None:
    """Store a sanitized live readiness result; no command text, stdout/stderr, env or secrets are persisted."""
    store.add_audit_event(LIVE_PROVIDER_ACCEPTANCE_EVENT, result.to_payload())


def _temporary_check_retry_at(payload: dict[str, Any], now: float) -> float | None:
    reason = payload.get("failure_reason")
    if payload.get("status") != "FAIL" or not isinstance(reason, str):
        return None
    delay = {
        "quota_rate_limit": DEFAULT_QUOTA_COOLDOWN_SECONDS,
        PROVIDER_TIMEOUT: DEFAULT_FAILURE_COOLDOWN_SECONDS,
        "transient_provider_failure": DEFAULT_FAILURE_COOLDOWN_SECONDS,
    }.get(reason)
    checked_at = valid_acceptance_time(payload.get("checked_at"), now)
    return checked_at + delay if checked_at is not None and delay is not None else None


def _temporary_check_expired(payload: dict[str, Any]) -> bool:
    now = time.time()
    retry_at = _temporary_check_retry_at(payload, now)
    return retry_at is not None and now >= retry_at


def _active_smoke_timeout_deadline(store: Store, name: str, now: float) -> float | None:
    # A task-scoped timeout also delays the provider-wide smoke check.
    from .provider_cooldown import cleared_at, retry_deadline
    from .provider_pool import PROVIDER_FAILURE_EVENT

    active = None
    for row in store.conn.execute(
        "SELECT payload, created_at FROM audit_events WHERE event_type=? AND created_at>?",
        (PROVIDER_FAILURE_EVENT, cleared_at(store, name)),
    ):
        try:
            failure = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if not isinstance(failure, dict) or failure.get("provider") != name or failure.get("reason") != PROVIDER_TIMEOUT:
            continue
        retry_at = retry_deadline(failure, float(row["created_at"]), DEFAULT_FAILURE_COOLDOWN_SECONDS)
        if now < retry_at:
            active = max(active or retry_at, retry_at)
    return active


def live_acceptance_capacity_retry_at(store: Store, adapter: Any, capability: str) -> float | None:
    """Project the earliest bounded automatic recheck of a failed smoke stage."""
    from .provider_cooldown import active_cooldowns
    from .provider_pool import _TEMPORARY_CAPACITY_OUTCOMES

    name = adapter.name
    payload = _latest_live_acceptance_payload(store, name)
    stage = {"code": "implementation", "review": "review"}.get(capability)
    if (payload is None or stage is None or payload.get(f"{stage}_checked") is not True
            or payload.get(f"{stage}_ready") is not False):
        return None
    now = time.time()
    retry_at = _temporary_check_retry_at(payload, now)
    if retry_at is None or _smoke_capacity(adapter) != CapacityKind.AVAILABLE:
        return None
    for entry in active_cooldowns(store, DEFAULT_FAILURE_COOLDOWN_SECONDS, now=now):
        if entry["provider"] != name:
            continue
        if entry["failure_class"] not in _TEMPORARY_CAPACITY_OUTCOMES:
            return None
        retry_at = max(retry_at, entry["retry_at"])
    timeout_retry_at = _active_smoke_timeout_deadline(store, name, now)
    return max(retry_at, timeout_retry_at) if timeout_retry_at is not None else retry_at


def refresh_expired_quota_checks(
    store: Store,
    project: Path,
    adapters: list[Any],
    *,
    deadline: float | None = None,
    should_stop: Callable[[], bool] = lambda: False,
    clock: Callable[[], float] = time.time,
) -> None:
    """Recheck quota, timeout and transient failures before a real window, never during diagnostics.

    The existing bounded smoke runs in a disposable repository, not the client checkout.
    An OS lock coalesces checks from concurrent starters; fresh failures renew the backoff.
    """
    from .provider_cooldown import active_cooldowns

    def due(adapter: Any) -> bool:
        name = adapter.name
        payload = _latest_live_acceptance_payload(store, name)
        if payload is None or not _temporary_check_expired(payload):
            return False
        # The smoke checkout has no record of the real project's operator pause.
        if (
            is_provider_paused(store, name)
            or getattr(adapter, "denied", None)
            or _smoke_capacity(adapter) != CapacityKind.AVAILABLE
        ):
            return False
        if any(item["provider"] == name for item in active_cooldowns(store, DEFAULT_FAILURE_COOLDOWN_SECONDS)):
            return False
        return _active_smoke_timeout_deadline(store, name, time.time()) is None

    for adapter in adapters:
        if should_stop() or (deadline is not None and clock() >= deadline):
            return
        if not due(adapter):
            continue
        key = hashlib.sha256(adapter.name.encode("utf-8")).hexdigest()
        lock = IntegrationLock(project / ".stagemesh" / "provider-checks" / f"{key}.lock", timeout_seconds=0)
        try:
            with lock.hold(adapter.name):
                if should_stop() or (deadline is not None and clock() >= deadline):
                    return
                if not due(adapter):
                    continue
                timeout = provider_smoke_timeout_seconds()
                if deadline is not None:
                    timeout = min(timeout, max(0.0, deadline - clock()) / 2)
                    if timeout <= 0:
                        return
                print(f"[stagemesh] {adapter.name}: refreshing expired provider check", file=sys.stderr, flush=True)
                try:
                    result = run_live_provider_smoke(
                        adapter, timeout_seconds=timeout,
                        should_stop=lambda: should_stop() or (deadline is not None and clock() >= deadline),
                        is_paused=lambda name=adapter.name: is_provider_paused(store, name),
                    )
                except Exception:  # noqa: BLE001 - fail closed without persisting provider output or secrets
                    result = LiveProviderSmokeResult(
                        "FAIL", adapter.name, ExecutionStatus.FAILED, None,
                        False, "code" in adapter.capabilities, "review" in adapter.capabilities,
                        False, False, False, "provider_refresh_failure",
                    )
                if result.failure_reason == "provider_smoke_cancelled":
                    return  # interruption is not new provider readiness evidence
                if result.failure_reason == "provider_smoke_paused":
                    continue
                with store.conn.atomic():
                    if is_provider_paused(store, adapter.name):
                        continue
                    record_live_provider_acceptance(store, result)
                print(f"[stagemesh] {adapter.name}: provider recheck {result.status}", file=sys.stderr, flush=True)
        except IntegrationLockTimeout:
            continue  # another starter owns the probe; never duplicate it or assume a pass


def live_provider_readiness(
    store: Store, provider: str, capability: str, *, ttl_seconds: float | None = None,
    adapter: object | None = None,
) -> tuple[bool, str]:
    payload = _latest_live_acceptance_payload(store, provider)
    if payload is None:
        return False, "live_acceptance_unproven: run stagemesh provider-acceptance --live --provider " + provider
    capability_prefix = {"code": "implementation", "review": "review"}.get(capability)
    capability_ready = capability_prefix is not None and (
        payload.get(f"{capability_prefix}_checked") is True
        and payload.get(f"{capability_prefix}_ready") is True
    )
    if capability_prefix is not None and payload.get(f"{capability_prefix}_checked") is not True:
        return False, (
            f"live_acceptance_unproven: the latest check did not exercise {capability}; "
            "run stagemesh provider-acceptance --live --provider " + provider
        )
    # Expiry requests a real recheck; it never establishes readiness on its own.
    if not capability_ready and _temporary_check_expired(payload):
        return False, (
            "live_acceptance_retry_due: temporary failure cooldown elapsed; a real run-window refreshes this check; "
            "or run stagemesh provider-acceptance --live --provider " + provider
        )
    if capability == "code" and (
        payload.get("implementation_checked") is not True or payload.get("implementation_ready") is not True
    ):
        if payload.get("timed_out") is True or payload.get("failure_reason") == PROVIDER_TIMEOUT:
            return False, "live_acceptance_failed: provider_timeout"
        if payload.get("failure_reason"):
            return False, f"live_acceptance_failed: {payload['failure_reason']}"
        return False, "live_acceptance_failed: implementation_not_ready"
    if capability == "review" and (payload.get("review_checked") is not True or payload.get("review_ready") is not True):
        if payload.get("timed_out") is True or payload.get("failure_reason") == PROVIDER_TIMEOUT:
            return False, "live_acceptance_failed: provider_timeout"
        if payload.get("failure_reason"):
            return False, f"live_acceptance_failed: {payload['failure_reason']}"
        return False, "live_acceptance_failed: review_not_ready"
    if capability not in {"code", "review"} and payload.get("status") != "PASS":
        reason = str(payload.get("failure_reason") or "live_acceptance_failed")
        return False, f"live_acceptance_failed: {reason}"
    if adapter is not None:
        identity_error = _live_command_error(payload, adapter, provider, capability)
        if identity_error is not None:
            return False, identity_error
    if _live_acceptance_is_stale(payload, ttl_seconds=ttl_seconds):
        return False, "live_acceptance_stale: run stagemesh provider-acceptance --live --provider " + provider
    return True, "live_acceptance_passed"


def _live_command_error(payload: dict[str, Any], adapter: object, provider: str, capability: str) -> str | None:
    saved = _saved_command_fingerprint(payload, adapter, capability)
    next_action = "run stagemesh provider-acceptance --live --provider " + provider
    if not isinstance(saved, str) or len(saved) != 64:
        return "live_acceptance_unproven: the saved check is not bound to the current command; " + next_action
    current = provider_command_fingerprint(adapter, capability)
    if current is None or saved != current:
        return "live_acceptance_command_changed: the stage command or executable changed; " + next_action
    return None


def _live_acceptance_is_stale(payload: dict[str, Any], *, now: float | None = None, ttl_seconds: float | None = None) -> bool:
    current = time.time() if now is None else now
    checked_at = valid_acceptance_time(payload.get("checked_at"), current)
    ttl = DEFAULT_LIVE_ACCEPTANCE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    return checked_at is None or current - checked_at > ttl


LIVE_MISSING, LIVE_FAILED, LIVE_STALE, LIVE_PASSING = "missing", "failed", "stale", "passing"
LIVE_RETRY_DUE = "retry_due"


def live_acceptance_status(
    store: Store, provider: str, capability: str = "code", *, ttl_seconds: float | None = None, now: float | None = None,
    adapter: object | None = None,
) -> dict[str, Any]:
    """The last live check for a provider as one of missing / failed / stale / passing, with its age and the TTL in force."""
    ttl = DEFAULT_LIVE_ACCEPTANCE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    payload = _latest_live_acceptance_payload(store, provider)
    ready, reason = live_provider_readiness(store, provider, capability, ttl_seconds=ttl_seconds, adapter=adapter)
    state = LIVE_PASSING if ready else LIVE_MISSING if payload is None else LIVE_STALE if reason.startswith("live_acceptance_stale") else LIVE_FAILED
    if reason.startswith("live_acceptance_retry_due"):
        state = LIVE_RETRY_DUE
    elif reason.startswith("live_acceptance_unproven"):
        state = LIVE_MISSING
    elif reason.startswith("live_acceptance_command_changed"):
        state = LIVE_STALE
    current = time.time() if now is None else now
    checked_at = None if payload is None else valid_acceptance_time(payload.get("checked_at"), current)
    age = None if checked_at is None else current - checked_at
    return {"state": state, "reason": reason, "checked_at": checked_at, "age_seconds": age, "ttl_seconds": ttl}


def _latest_live_acceptance_payload(store: Store, provider: str) -> dict[str, Any] | None:
    rows = store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type=? ORDER BY created_at DESC, rowid DESC",
        (LIVE_PROVIDER_ACCEPTANCE_EVENT,),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and str(payload.get("provider", "")).casefold() == provider.casefold():
            return payload
    return None


def _prepare_smoke_project(project: Path) -> None:
    (project / ".stagemesh" / "contracts").mkdir(parents=True)
    (project / "provider-smoke.txt").write_text("before\n", encoding="utf-8")
    contract = {
        "objective": "Change provider-smoke.txt so it contains exactly: after",
        "allowed_files": ["provider-smoke.txt"],
        "required_tests": [
            {
                "name": "provider-smoke-content",
                "command": [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; assert Path('provider-smoke.txt').read_text(encoding='utf-8').strip() == 'after'",
                ],
            }
        ],
    }
    (project / ".stagemesh" / "contracts" / "provider-smoke.json").write_text(
        json.dumps(contract),
        encoding="utf-8",
    )
    git = GitWorkspace(project)
    git.init_if_needed()
    git.commit_all("Initial provider smoke fixture")


def _provider_smoke_git_failure_reason(exc: GitError) -> str:
    message = str(exc).lower()
    if "permission denied" in message or "unable to index file" in message:
        return "provider_smoke_git_permission_denied"
    return "provider_smoke_git_error"


def _candidate_file(project: Path, candidate_sha: str, path: str) -> str | None:
    result = GitWorkspace(project).run("show", f"{candidate_sha}:{path}", check=False)
    return result.stdout if result.returncode == 0 else None


def _manual_review_candidate(project: Path) -> str:
    (project / "provider-smoke.txt").write_text("after\n", encoding="utf-8")
    return GitWorkspace(project).commit_all("StageMesh provider review smoke candidate")
