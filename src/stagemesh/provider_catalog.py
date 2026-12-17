"""Provider adapter catalog and side-effect-free local discovery.

The catalog combines bundled adapters with independently installed entry-point
plugins. It is not the project provider registry: ``stagemesh init`` merges
locally available entries into ``.stagemesh/config.json`` and runtime routing
uses that project registry. Discovery never launches, authenticates, or
authorizes a provider.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from importlib import metadata
from typing import Any

READ_ONLY_GIT_TOOLS = (
    "Bash(git status*),Bash(git diff*),Bash(git log*),"
    "Bash(git show*),Bash(git rev-parse*)"
)


@dataclass(frozen=True)
class ProviderDefinition:
    """A supported adapter definition, separate from project enablement."""

    name: str
    executable: str
    command: str
    legacy_command: str
    command_env: str
    implement_rank: int
    review_rank: int
    capabilities: tuple[str, ...] = ("IMPLEMENT", "REVIEW")
    discover_models: Callable[[Sequence[str] | None, float], dict[str, object]] | None = None
    parse_effective_model: Callable[[str, str], tuple[str | None, bool]] | None = None


_DISCOVERY_PROGRESS = re.compile(r"^\s*fetching\s+available\s+models", re.IGNORECASE)
_CODEX_CLI_BANNER_RE = re.compile(r"^OpenAI Codex v\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?$")
_CODEX_CLI_DIVIDER = "--------"
_CODEX_STDERR_DENIAL_MARKERS = (
    "model_not_found",
    "model_not_in_accessible_catalog",
    "defaulting to fallback model",
)


def _discover_bundled_agy_models(
    command: Sequence[str] | None, timeout_seconds: float
) -> dict[str, object]:
    """Bundled AGY adapter hook for read-only, non-billable `agy models` discovery."""
    from .provider_models import SNAPSHOT_INSPECTED, _parse_agy_snapshot

    checked_at = time.time()
    executable = command[0] if command else shutil.which("agy")
    if not executable:
        return {
            "provider": "agy",
            "status": "PROVIDER_UNAVAILABLE",
            "source": "cli:agy_models",
            "available_models": [],
            "checked_at": checked_at,
        }
    try:
        completed = subprocess.run(
            [executable, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "provider": "agy",
            "status": "DISCOVERY_UNAVAILABLE",
            "source": "cli:agy_models",
            "available_models": [],
            "checked_at": checked_at,
            "error": str(exc)[:200],
        }
    if completed.returncode != 0:
        return {
            "provider": "agy",
            "status": "DISCOVERY_UNAVAILABLE",
            "source": "cli:agy_models",
            "available_models": [],
            "checked_at": checked_at,
            "error": f"exit_code:{completed.returncode}",
        }
    lines = [
        line for line in completed.stdout.replace("\r\n", "\n").splitlines()
        if line.strip() and not _DISCOVERY_PROGRESS.match(line)
    ]
    status, models = _parse_agy_snapshot("\n".join(lines)) if lines else ("INVALID_SNAPSHOT", [])
    return {
        "provider": "agy",
        "status": "DISCOVERED" if status == SNAPSHOT_INSPECTED else status,
        "source": "cli:agy_models",
        "available_models": models,
        "checked_at": checked_at,
    }


def _parse_bundled_codex_effective_model(_stdout: str, stderr: str) -> tuple[str | None, bool]:
    """Bundled Codex CLI adapter hook for bounded startup-header effective-model attestation.

    Parses strictly before the transcript begins (`user`/`codex`/`assistant`). Returns
    `(model, False)` when a single valid header is present, `(None, False)` when stderr has
    no Codex header or denial markers, and `(None, True)` on malformed/conflicting headers
    or model-denial markers (forcing fail-closed).
    """
    from .provider_models import safe_model_id

    if not stderr:
        return None, False
    lower = stderr.casefold()
    if any(marker in lower for marker in _CODEX_STDERR_DENIAL_MARKERS):
        return None, True
    lines = [line.rstrip("\r") for line in stderr.splitlines()]
    models: list[str] = []
    saw_banner = False
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if stripped in {"user", "codex", "assistant"}:
            break
        if _CODEX_CLI_BANNER_RE.match(stripped):
            if i + 1 >= len(lines) or lines[i + 1].strip() != _CODEX_CLI_DIVIDER:
                return None, True
            saw_banner = True
            i += 2
            header_fields: dict[str, list[str]] = {}
            closed = False
            while i < len(lines):
                entry = lines[i].strip()
                if entry in {"user", "codex", "assistant"}:
                    return None, True
                if entry == _CODEX_CLI_DIVIDER:
                    closed = True
                    i += 1
                    break
                if ":" in entry:
                    key, val = entry.split(":", 1)
                    header_fields.setdefault(key.strip().casefold(), []).append(val.strip())
                i += 1
            if not closed:
                return None, True
            model_vals = header_fields.get("model", [])
            provider_vals = header_fields.get("provider", [])
            session_vals = header_fields.get("session id", [])
            if (
                len(model_vals) != 1
                or len(provider_vals) != 1
                or len(session_vals) != 1
                or not provider_vals[0]
                or not session_vals[0]
            ):
                return None, True
            cleaned = safe_model_id(model_vals[0])
            if cleaned is None:
                return None, True
            models.append(cleaned)
            continue
        i += 1
    if not models:
        return None, saw_banner
    unique = {m.casefold() for m in models}
    if len(unique) != 1:
        return None, True
    return models[0], False


PROVIDER_CATALOG = (
    ProviderDefinition(
        "codex", "codex",
        "codex exec --approve-for-me --ignore-user-config --ephemeral",
        "codex exec",
        "STAGEMESH_CODEX_CMD", 0, 3,
        parse_effective_model=_parse_bundled_codex_effective_model,
    ),
    ProviderDefinition(
        "claude", "claude",
        (
            "claude -p --permission-mode acceptEdits --permission-prompts none "
            "--safe-mode --no-chrome --no-session-persistence --disable-slash-commands "
            "--strict-mcp-config "
            f"--allowedTools 'Edit,Write,MultiEdit,{READ_ONLY_GIT_TOOLS},"
            "Bash(python *),Bash(pytest *),Bash(ruff *)'"
        ),
        "claude -p", "STAGEMESH_CLAUDE_CMD", 2, 0,
    ),
    ProviderDefinition(
        "grok", "grok",
        (
            "grok --permission-mode dontAsk --disable-web-search --no-subagents "
            "--tools Read,Grep,Edit,Bash --allow Edit "
            "--allow 'Bash(git status*)' --allow 'Bash(git diff*)' --allow 'Bash(git log*)' "
            "--allow 'Bash(git show*)' --allow 'Bash(git rev-parse*)' "
            "--allow 'Bash(python *)' --allow 'Bash(pytest *)' --allow 'Bash(ruff *)'"
        ),
        "grok", "STAGEMESH_GROK_CMD", 1, 1,
    ),
    ProviderDefinition(
        "agy", "agy", "agy --mode accept-edits --sandbox --disable-slash-commands",
        "agy", "STAGEMESH_AGY_CMD", 3, 2,
        discover_models=_discover_bundled_agy_models,
    ),
)

PREVIOUS_UNSAFE_BUNDLED_COMMANDS = {
    "codex": (
        "codex exec --sandbox workspace-write",
        "codex exec --sandbox workspace-write --ignore-user-config --ephemeral",
    ),
    "claude": (
        (
            "claude -p --permission-mode acceptEdits --permission-prompts none "
            f"--allowedTools 'Edit,Write,MultiEdit,{READ_ONLY_GIT_TOOLS},"
            "Bash(python *),Bash(pytest *),Bash(ruff *)'"
        ),
    ),
    "grok": (
        (
            "grok --permission-mode acceptEdits --always-approve "
            "--allow Edit --allow Write --allow MultiEdit "
            "--allow 'Bash(git status*)' --allow 'Bash(git diff*)' --allow 'Bash(git log*)' "
            "--allow 'Bash(git show*)' --allow 'Bash(git rev-parse*)' "
            "--allow 'Bash(python *)' --allow 'Bash(pytest *)' --allow 'Bash(ruff *)'"
        ),
        (
            "grok --permission-mode acceptEdits --disable-web-search --no-subagents "
            "--tools read_file,list_dir,grep,run_terminal_command "
            "--allow Edit --allow Write --allow MultiEdit "
            "--allow 'Bash(git status*)' --allow 'Bash(git diff*)' --allow 'Bash(git log*)' "
            "--allow 'Bash(git show*)' --allow 'Bash(git rev-parse*)' "
            "--allow 'Bash(python *)' --allow 'Bash(pytest *)' --allow 'Bash(ruff *)'"
        ),
    ),
    "agy": ("agy --mode accept-edits",),
}

PROVIDER_PLUGIN_GROUP = "stagemesh.providers"


@lru_cache(maxsize=1)
def _provider_plugins() -> tuple[ProviderDefinition, ...]:
    """Load independently installed provider adapter plugins through Python entry points."""
    try:
        points = metadata.entry_points()
        selected = (
            points.select(group=PROVIDER_PLUGIN_GROUP)
            if hasattr(points, "select")
            else points.get(PROVIDER_PLUGIN_GROUP, ())
        )
    except (OSError, ValueError):
        return ()
    definitions: list[ProviderDefinition] = []
    for point in sorted(selected, key=lambda item: item.name):
        try:
            raw: Any = point.load()
            raw = raw() if callable(raw) else raw
            if isinstance(raw, ProviderDefinition):
                definition = raw
            elif isinstance(raw, dict):
                command = str(raw["command"])
                discover_hook = raw.get("discover_models")
                parse_hook = raw.get("parse_effective_model")
                definition = ProviderDefinition(
                    name=str(raw.get("name") or point.name),
                    executable=str(raw["executable"]),
                    command=command,
                    legacy_command=str(raw.get("legacy_command") or command),
                    command_env=str(raw.get("command_env") or ""),
                    implement_rank=int(raw.get("implement_rank", 100)),
                    review_rank=int(raw.get("review_rank", 100)),
                    capabilities=tuple(
                        str(item)
                        for item in raw.get("capabilities", ("IMPLEMENT", "REVIEW"))
                    ),
                    discover_models=discover_hook if callable(discover_hook) else None,
                    parse_effective_model=parse_hook if callable(parse_hook) else None,
                )
            else:
                continue
        except (ImportError, AttributeError, KeyError, TypeError, ValueError):
            continue
        if definition.name and definition.executable and definition.command:
            definitions.append(definition)
    return tuple(definitions)


def catalog_definitions() -> tuple[ProviderDefinition, ...]:
    """Bundled adapters plus provider plugins, with bundled names protected from replacement."""
    definitions = list(PROVIDER_CATALOG)
    known = {item.name for item in definitions}
    for item in _provider_plugins():
        if item.name not in known:
            definitions.append(item)
            known.add(item.name)
    return tuple(definitions)


def catalog_definition(name: str, *, exact: bool = False) -> ProviderDefinition | None:
    """Return the registered ProviderDefinition for ``name``.

    An exact name match always wins. When ``exact=True`` (used for runtime attestation), only an
    exact name match is accepted so a configured non-catalog provider cannot inherit a differently
    cased plugin's hooks. Otherwise a case-insensitive match is used only when unambiguous.
    """
    if not isinstance(name, str) or not name.strip():
        return None
    definitions = catalog_definitions()
    for item in definitions:
        if item.name == name:
            return item
    if exact:
        return None
    folded = name.strip().casefold()
    matches = [item for item in definitions if item.name.casefold() == folded]
    return matches[0] if len(matches) == 1 else None


def catalog_names() -> tuple[str, ...]:
    return tuple(item.name for item in catalog_definitions())


def catalog_commands() -> dict[str, str]:
    return {
        item.name: (os.environ.get(item.command_env) if item.command_env else None) or item.command
        for item in catalog_definitions()
    }


def discovered_provider_entries(
    which: Callable[[str], str | None] = shutil.which,
) -> dict[str, dict[str, object]]:
    """Return available catalog providers as config entries, without execution.

    An explicit command environment override also counts as local availability,
    but its value is never persisted because it may contain sensitive flags.
    """

    entries: dict[str, dict[str, object]] = {}
    for item in catalog_definitions():
        override = os.environ.get(item.command_env) if item.command_env else None
        if override is None and which(item.executable) is None:
            continue
        entries[item.name] = {
            "command": item.command,
            "capabilities": list(item.capabilities),
        }
    return entries


def migrate_unsafe_bundled_provider_commands(providers: dict[str, object]) -> tuple[str, ...]:
    """Replace only exact StageMesh-generated unsafe defaults from older releases.

    User-customized commands and plugin providers are deliberately left unchanged.
    Runtime invocation hardening remains authoritative even when no saved command
    qualifies for this narrow on-disk migration.
    """

    current = {item.name: item.command for item in PROVIDER_CATALOG}
    changed: list[str] = []
    for name, previous in PREVIOUS_UNSAFE_BUNDLED_COMMANDS.items():
        entry = providers.get(name)
        if not isinstance(entry, dict) or entry.get("command") not in previous:
            continue
        entry["command"] = current[name]
        changed.append(name)
    return tuple(sorted(changed))


def write_capable_command(name: str, command: str) -> str:
    item = next((item for item in catalog_definitions() if item.name == name), None)
    if item is not None and shlex.split(command) == shlex.split(item.legacy_command):
        return item.command
    return command


# Same unset value as provider_pool.DEFAULT_PRIORITY. Not imported: that module imports this one.
_UNSET_POOL_PRIORITY = 100


def balanced_provider_pools(
    names: set[str] | tuple[str, ...] | list[str],
    priorities: Mapping[str, int] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Build balanced pools from the project's provider registry.

    A configured priority is the first sort key (lower number first). Catalog
    implement_rank and review_rank only break ties, so they cannot place Codex
    ahead of a higher-priority configured provider. Names without a configured
    priority use 100, matching pool selection.
    """

    configured = priorities or {}
    definitions = {item.name: item for item in catalog_definitions()}

    def rank(name: str, stage: str) -> tuple[int, int, str]:
        item = definitions.get(name)
        catalog_rank = (
            len(definitions)
            if item is None
            else item.implement_rank if stage == "IMPLEMENT" else item.review_rank
        )
        return (configured.get(name, _UNSET_POOL_PRIORITY), catalog_rank, name)

    unique = set(names)
    return {
        stage: tuple(sorted(unique, key=lambda name: rank(name, stage)))
        for stage in ("IMPLEMENT", "REVIEW")
    }
