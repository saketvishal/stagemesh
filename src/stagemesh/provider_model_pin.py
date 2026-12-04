"""Preview and replace an explicit Codex stage model without changing routing."""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

from .config import ProviderSpec, load_config
from .config_edit import (
    ConfigConflictError,
    ConfigSnapshot,
    _file_identity,
    edit_config,
    read_config_snapshot,
)
from .provider_acceptance import _linux_direct_script_interpreter, provider_command_fingerprint
from .provider_authorization import denial, pinned_model, program_name
from .provider_models import safe_model_id
from .providers import (
    RuntimeCommandAdapter,
    _command_and_input,
    _set_command_option,
    adapters_from_config,
    resolve_executable,
)

_STAGE_COMMANDS = {"IMPLEMENT": ("implement_command", "code"), "REVIEW": ("review_command", "review")}
_CODEX_FLAGS = {"--approve-for-me", "--ignore-user-config", "--ephemeral", "--json", "--skip-git-repo-check"}
_CommandFiles = tuple[tuple[str, tuple[int, ...]], ...]
_StageIdentity = tuple[tuple[str, ...], str, _CommandFiles]


class _PinError(ValueError):
    pass


class PinPublicationRefused(ValueError):
    """A caller-owned publication guard refused the save."""


@dataclass(frozen=True)
class PinPublication:
    prepare: Callable[[Path, str], None]
    verify_staged: Callable[[], None]
    verify_staged_identity: Callable[[], None]
    verify_installed: Callable[[Path], None]
    require_unexpired: Callable[[], None]


@dataclass(frozen=True)
class _PinPlan:
    entry: dict[str, object]
    key: str
    command: tuple[str, ...]
    proposed_adapter: RuntimeCommandAdapter
    identity: _StageIdentity
    old_model: str
    new_model: str
    revision: str

    def receipt(self, stage: str, status: str) -> dict[str, object]:
        return {
            "status": status,
            "provider": "codex",
            "stage": stage,
            "old_model_id": self.old_model,
            "new_model_id": self.new_model,
            "model_status": "OPERATOR_SPECIFIED_UNVERIFIED",
            "revision": self.revision,
        }


def _codex_adapter(project: Path, path: Path, capability: str) -> tuple[ProviderSpec | None, RuntimeCommandAdapter]:
    config = load_config(project, config_path=path, detect_remote=False)
    if not config.providers_explicit or "codex" not in config.provider_commands:
        raise _PinError("PROVIDER_NOT_CONFIGURED")
    if "codex" not in (config.authorized_providers or ()):
        raise _PinError("PROVIDER_NOT_AUTHORIZED")
    adapter = next(candidate for candidate in adapters_from_config(config, unattended=True) if candidate.name == "codex")
    if adapter.denied:
        raise _PinError("PROVIDER_NOT_AUTHORIZED")
    if capability not in adapter.capabilities:
        raise _PinError("STAGE_COMMAND_REQUIRED")
    return config.provider_specs.get("codex"), adapter


def _model_option(command: tuple[str, ...], model: str) -> str:
    if program_name(command[0]) != "codex" or command[1:2] != ("exec",):
        raise _PinError("UNSUPPORTED_STAGE_COMMAND")
    args = tuple(arg for arg in command[2:] if arg not in _CODEX_FLAGS)
    flags = [arg for arg in command[2:] if arg in _CODEX_FLAGS]
    if len(flags) != len(set(flags)):
        raise _PinError("UNSUPPORTED_STAGE_COMMAND")
    if args in (("--model", model), (f"--model={model}",)):
        return "--model"
    if args == ("-m", model):
        return "-m"
    raise _PinError("UNSUPPORTED_STAGE_COMMAND")


def _direct_executable(configured: str) -> Path | None:
    path = Path(configured)
    if "/" not in configured and "\\" not in configured and not path.drive:
        return None
    if not path.is_absolute() or not path.is_file() or shutil.which(configured) is None:
        raise _PinError("EXECUTABLE_IDENTITY_UNVERIFIED")
    return path


def _stage_command(
    adapter: RuntimeCommandAdapter, capability: str, project: Path, configured_executable: str,
) -> tuple[str, ...]:
    direct = _direct_executable(configured_executable)
    command = adapter.command_for(capability)
    if direct is not None:
        if Path(command[0]).resolve() != direct.resolve():
            raise _PinError("EXECUTABLE_IDENTITY_UNVERIFIED")
        resolved = str(direct)
    else:
        resolved = resolve_executable(command[0], adapter.name)
    if not isinstance(resolved, str) or not Path(resolved).is_absolute():
        raise _PinError("EXECUTABLE_IDENTITY_UNVERIFIED")
    bound = (resolved, *command[1:])
    if denial(adapter.name, bound, adapter.allowed_at_build, unattended=True, project=project):
        raise _PinError("PROVIDER_NOT_AUTHORIZED")
    return bound


def _command_files(command: tuple[str, ...]) -> _CommandFiles:
    try:
        executable = Path(command[0]).resolve(strict=True)
        executable_stat = executable.stat()
        if not stat.S_ISREG(executable_stat.st_mode):
            raise OSError("provider executable must be a regular file")
        files = ((str(executable), _file_identity(executable_stat)),)
        interpreter = _linux_direct_script_interpreter(executable) if sys.platform == "linux" else None
        if interpreter is not None:
            files += ((str(interpreter), _file_identity(interpreter.stat())),)
        return files
    except (OSError, RuntimeError, ValueError) as exc:
        raise _PinError("EXECUTABLE_IDENTITY_UNVERIFIED") from exc


def _stage_identity(
    adapter: RuntimeCommandAdapter, capability: str, project: Path, configured_executable: str,
) -> _StageIdentity:
    bound = _stage_command(adapter, capability, project, configured_executable)
    files = _command_files(bound)
    # With an absolute executable the existing fingerprint never needs to infer a suffix from an absolute bare name.
    fingerprint = provider_command_fingerprint(SimpleNamespace(command=bound), capability, launch_cwd=project)
    if not isinstance(fingerprint, str) or _command_files(bound) != files:
        raise _PinError("EXECUTABLE_IDENTITY_UNVERIFIED")
    return bound, fingerprint, files


def _plan(
    project: Path, path: Path, snapshot: ConfigSnapshot, data: dict[str, object], stage: str, model: str,
) -> _PinPlan:
    key, capability = _STAGE_COMMANDS[stage]
    providers = data.get("providers")
    entry = providers.get("codex") if isinstance(providers, dict) else None
    configured = entry.get(key) if isinstance(entry, dict) else None
    args = tuple(shlex.split(configured)) if isinstance(configured, str) else ()
    if args:
        _direct_executable(args[0])
    spec, adapter = _codex_adapter(project, path, capability)
    raw = snapshot.original
    if raw is None or not isinstance(entry, dict) or not isinstance(entry.get("command"), str) or not args:
        raise _PinError("STAGE_COMMAND_REQUIRED")
    operator_models = spec.operator_models if spec is not None else ()
    if safe_model_id(model, operator_models) is None:
        raise _PinError("INVALID_MODEL_ID")
    previous = safe_model_id(pinned_model(args), operator_models)
    effective = adapter.command_for(capability)
    if previous is None or args[1:] != effective[1:]:
        raise _PinError("UNSUPPORTED_STAGE_COMMAND")
    flag = _model_option(args, previous)
    updated = tuple(_set_command_option(list(args), flag, model))
    proposed = replace(adapter, **{key: updated})
    proposed_effective = proposed.command_for(capability)
    launch, _ = _command_and_input(proposed_effective, "", structured_review=stage == "REVIEW")
    if pinned_model(launch) != model:
        raise _PinError("UNSUPPORTED_STAGE_COMMAND")
    current_identity = _stage_identity(adapter, capability, project, args[0])
    proposed_identity = _stage_identity(proposed, capability, project, updated[0])
    identity = (
        "codex-stage-pin-v3", str(project), stage, snapshot.identity, hashlib.sha256(raw).hexdigest(),
        effective, current_identity, proposed_effective, proposed_identity,
    )
    revision = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return _PinPlan(entry, key, updated, proposed, proposed_identity, previous, model, revision)


def _save(
    project: Path, path: Path, stage: str, model: str, revision: str,
    publication: PinPublication | None,
) -> dict[str, object]:
    with edit_config(path) as edit:
        plan = _plan(project, path, edit.snapshot, edit.data, stage, model)
        if revision != plan.revision:
            raise ConfigConflictError("revision does not match the pin preview")
        _, capability = _STAGE_COMMANDS[stage]

        def require_identity(adapter: RuntimeCommandAdapter) -> None:
            identity = _stage_identity(adapter, capability, project, plan.command[0])
            if identity != plan.identity:
                raise ConfigConflictError("provider command changed during save")

        def require_final_identity() -> None:
            # Avoid hashing the full executable after the final config identity check.
            expected_command, _, expected_files = plan.identity
            try:
                command = _stage_command(plan.proposed_adapter, capability, project, plan.command[0])
                matches = command == expected_command and _command_files(command) == expected_files
            except _PinError:
                matches = False
            if not matches:
                raise ConfigConflictError("provider command changed during save")

        def verify_config_and_command() -> None:
            if publication is not None:
                publication.verify_staged()
                edit._check_original_identity()
            require_final_identity()

        def require_publication_ready() -> None:
            if publication is not None:
                publication.verify_staged()
                edit._check_original_identity()
            require_final_identity()
            if publication is not None:
                publication.verify_staged_identity()

        def validate(candidate: Path) -> None:
            _direct_executable(plan.command[0])
            _, adapter = _codex_adapter(project, candidate, capability)
            require_identity(adapter)

        if plan.old_model == plan.new_model:
            require_final_identity()
            edit._check_original()
            require_final_identity()
            edit._check_original_identity()
            if publication is not None:
                publication.require_unexpired()
            return plan.receipt(stage, "UNCHANGED")

        plan.entry[plan.key] = shlex.join(plan.command)
        edit.write(
            validate=validate,
            before_replace=lambda: require_identity(plan.proposed_adapter),
            prepare_replace=publication.prepare if publication is not None else None,
            final_check=verify_config_and_command,
            before_publication=require_publication_ready if publication is not None else None,
            publication_deadline=publication.require_unexpired if publication is not None else None,
            backup=True,
        )
        if publication is not None:
            # Verify the installed file while the config writer lock is still held.
            # A mismatch leaves the backup available and does not record SAVED.
            publication.verify_installed(edit.path)
    return plan.receipt(stage, "SAVED")


def update_model_pin(
    project: Path, provider: str, stage: str, model: str, revision: str | None,
    *, publication: PinPublication | None = None,
) -> tuple[int, dict[str, object]]:
    if provider != "codex":
        return 2, {"status": "UNSUPPORTED_PROVIDER"}
    if stage not in _STAGE_COMMANDS:
        return 2, {"status": "UNSUPPORTED_STAGE"}
    try:
        project = project.resolve()
        path = project / ".stagemesh" / "config.json"
        if not path.exists():
            return 2, {"status": "PROVIDER_NOT_CONFIGURED"}
        if revision is not None:
            return 0, _save(project, path, stage, model, revision, publication)
        snapshot, data = read_config_snapshot(path)
        plan = _plan(project, path, snapshot, data, stage, model)
        if read_config_snapshot(path)[0] != snapshot:
            raise ConfigConflictError("config changed during preview")
        return 0, plan.receipt(stage, "PREVIEW")
    except ConfigConflictError:
        return 2, {"status": "CONFIG_CONFLICT"}
    except _PinError as exc:
        return 2, {"status": str(exc)}
    except PinPublicationRefused:
        raise
    except (OSError, ValueError, OverflowError, RecursionError):
        return 2, {"status": "INVALID_CONFIGURATION"}
