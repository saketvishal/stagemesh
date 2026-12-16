"""Read-only inspection of operator-supplied provider model metadata."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import BinaryIO

from .config import load_config
from .providers import adapters_from_config
from .redaction import SECRET_MARKERS, redact_output

MAX_SNAPSHOT_BYTES = 32 * 1024
MAX_SNAPSHOT_MODELS = 100
SNAPSHOT_INSPECTED = "OPERATOR_SNAPSHOT_UNVERIFIED"
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,127}")
_AGY_ROW = re.compile(r"([a-z0-9]+(?:-[a-z0-9]+)*)(?: {2,}|[ \t]*\t[ \t]*)(.+)")
_CREDENTIAL_PREFIXES = (
    "aiza", "akia", "asia", "dckr_pat_", "eyj", "gho_", "ghp_", "ghr_", "ghs_", "ghu_",
    "github_pat_", "glpat-", "hf_", "npm_", "pypi-", "sk-", "xai-", "xoxa-", "xoxb-",
    "xoxp-", "xoxr-", "xoxs-", "ya29.",
)
_CREDENTIAL_PREFIX = re.compile(
    r"(?:^|[._:/+\-])(?:" + "|".join(map(re.escape, _CREDENTIAL_PREFIXES)) + ")",
)


def safe_model_id(model: str | None, operator_models: tuple[str, ...] = ()) -> str | None:
    """Return a bounded identifier safe for operator display, or withhold the whole value."""
    if model is None or ":/" in model or model[1:2] == ":" or not _MODEL_ID.fullmatch(model):
        return None
    parts = model.split("/")
    # A namespaced model looks like a relative path without a matching declaration.
    if len(parts) > 1 and (model not in operator_models or {"", ".", ".."}.intersection(parts)):
        return None
    lower = model.lower()
    if (
        lower.startswith("file:")
        or any(marker in lower for marker in SECRET_MARKERS)
        or redact_output(model) != model
        or _CREDENTIAL_PREFIX.search(lower)
    ):
        return None
    return model


def _parse_agy_snapshot(text: str) -> tuple[str, list[str]]:
    lines = text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    if len(lines) > MAX_SNAPSHOT_MODELS:
        return "TOO_MANY_MODELS", []
    model_ids: dict[str, None] = {}
    for line in lines:
        row = _AGY_ROW.fullmatch(line)
        if row is None:
            return "INVALID_SNAPSHOT", []
        model, label = row.groups()
        if not label.strip() or not label.isprintable() or safe_model_id(model) is None or model in model_ids:
            return "INVALID_SNAPSHOT", []
        model_ids[model] = None
    return SNAPSHOT_INSPECTED, list(model_ids)


class _AmbiguousSnapshot(ValueError):
    pass


def _distinct_snapshot_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _AmbiguousSnapshot
        result[key] = value
    return result


def _invalid_json_constant(_value: str) -> None:
    raise ValueError


def _parse_codex_snapshot(text: str) -> tuple[str, list[str]]:
    try:
        response = json.loads(
            text, object_pairs_hook=_distinct_snapshot_object, parse_constant=_invalid_json_constant,
        )
    except _AmbiguousSnapshot:
        return "AMBIGUOUS_SNAPSHOT", []
    except (ValueError, RecursionError):
        return "INVALID_SNAPSHOT", []
    if (
        not isinstance(response, dict)
        or "method" in response
        or "error" in response
        or response.get("jsonrpc", "2.0") != "2.0"
    ):
        return "INVALID_SNAPSHOT", []
    request_id = response.get("id")
    if not isinstance(request_id, str) and type(request_id) is not int:
        return "INVALID_SNAPSHOT", []
    result = response.get("result")
    if not isinstance(result, dict) or not isinstance(data := result.get("data"), list):
        return "INVALID_SNAPSHOT", []
    cursor = result.get("nextCursor")
    if "nextCursor" not in result or isinstance(cursor, str):
        return "INCOMPLETE_SNAPSHOT", []
    if cursor is not None:
        return "INVALID_SNAPSHOT", []
    if len(data) > MAX_SNAPSHOT_MODELS:
        return "TOO_MANY_MODELS", []
    model_ids: dict[str, None] = {}
    for row in data:
        if not isinstance(row, dict) or not isinstance(model := row.get("model"), str) or safe_model_id(model) is None:
            return "INVALID_SNAPSHOT", []
        if model in model_ids:
            return "AMBIGUOUS_SNAPSHOT", []
        model_ids[model] = None
    return SNAPSHOT_INSPECTED, list(model_ids)


def inspect_model_snapshot(project: Path, provider: str, stream: BinaryIO | None) -> tuple[str, list[str]]:
    """Inspect saved catalog output without querying a provider or its account."""
    if provider not in {"agy", "codex"}:
        return "UNSUPPORTED_PROVIDER", []
    try:
        config = load_config(project, detect_remote=False)
        if not config.providers_explicit or provider not in config.provider_commands:
            return "PROVIDER_NOT_CONFIGURED", []
        if provider not in (config.authorized_providers or ()):
            return "PROVIDER_NOT_AUTHORIZED", []
        adapter = next(item for item in adapters_from_config(config, unattended=True) if item.name == provider)
    except (OSError, ValueError, OverflowError, RecursionError):
        return "CONFIGURATION_UNAVAILABLE", []
    if adapter.denied:
        return "PROVIDER_NOT_AUTHORIZED", []
    if stream is None or stream.isatty():
        return "SNAPSHOT_REQUIRED", []
    try:
        raw = stream.read(MAX_SNAPSHOT_BYTES + 1)
    except (OSError, ValueError):
        return "SNAPSHOT_UNAVAILABLE", []
    if len(raw) > MAX_SNAPSHOT_BYTES:
        return "SNAPSHOT_TOO_LARGE", []
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "INVALID_SNAPSHOT", []
    if provider == "codex":
        return _parse_codex_snapshot(text)
    return _parse_agy_snapshot(text)


_ALIAS_SUFFIX = re.compile(r"(?::latest|-latest)\Z", re.IGNORECASE)
_DISCOVERY_PROGRESS = re.compile(r"^\s*fetching\s+available\s+models", re.IGNORECASE)
MODEL_FAILURE_SCOPES = frozenset({"model_specific", "provider_account"})


def failure_scope(reason: str | None) -> str | None:
    """Distinguish model-specific failures from provider/account-wide failures."""
    if not reason:
        return None
    if reason == "model_unavailable":
        return "model_specific"
    if reason in {
        "quota_rate_limit",
        "authentication_failure",
        "provider_permission_denied",
        "provider_unavailable",
        "transient_provider_failure",
        "provider_failure",
        "provider_timeout",
        "repeated_no_progress",
    }:
        return "provider_account"
    return None


def canonical_model_id(
    model: str | None,
    aliases: Mapping[str, str] | None = None,
) -> str | None:
    """Normalize a model identifier and resolve explicit alias mappings for collision checks."""
    if not isinstance(model, str):
        return None
    cleaned = model.strip()
    if not cleaned:
        return None
    normalized_aliases: dict[str, str] = {}
    if aliases:
        for key, target in aliases.items():
            if isinstance(key, str) and isinstance(target, str) and key.strip() and target.strip():
                normalized_aliases[key.strip().casefold()] = target.strip().casefold()
    current = cleaned.casefold()
    seen: set[str] = set()
    for _ in range(8):
        if current in seen:
            return None  # cyclic alias chain fails closed
        seen.add(current)
        if current in normalized_aliases:
            current = normalized_aliases[current]
            continue
        stripped_prefix = current.removeprefix("models/")
        if stripped_prefix != current and stripped_prefix in normalized_aliases:
            current = normalized_aliases[stripped_prefix]
            continue
        stripped_suffix = _ALIAS_SUFFIX.sub("", stripped_prefix)
        if stripped_suffix != current and stripped_suffix in normalized_aliases:
            current = normalized_aliases[stripped_suffix]
            continue
        current = stripped_suffix
        break
    else:
        return None  # overlong alias chain fails closed
    return current or None


def models_are_distinct(
    left_requested: str | None,
    left_effective: str | None,
    right_requested: str | None,
    right_effective: str | None,
    *,
    aliases: Mapping[str, str] | None = None,
    require_verified_effective: bool = True,
    authorized_models: Sequence[str] = (),
) -> tuple[bool, str]:
    """Verify two same-provider executions used genuinely distinct, non-aliased, authorized models."""
    left_eff_norm = canonical_model_id(left_effective, aliases)
    right_eff_norm = canonical_model_id(right_effective, aliases)
    left_req_norm = canonical_model_id(left_requested, aliases)
    right_req_norm = canonical_model_id(right_requested, aliases)
    if require_verified_effective:
        if left_eff_norm is None or right_eff_norm is None or left_req_norm is None or right_req_norm is None:
            return False, "effective_model_unverified"
        if authorized_models:
            allowed_norm = {
                norm for m in authorized_models
                if (norm := canonical_model_id(m, aliases)) is not None
            }
            if left_eff_norm not in allowed_norm or right_eff_norm not in allowed_norm:
                return False, "effective_model_not_authorized"
    if left_eff_norm is not None and right_eff_norm is not None and left_eff_norm == right_eff_norm:
        return False, "model_alias_collision"
    if left_req_norm is not None and right_req_norm is not None and left_req_norm == right_req_norm:
        return False, "model_alias_collision"
    if left_eff_norm is not None and right_req_norm is not None and left_eff_norm == right_req_norm:
        return False, "model_alias_collision"
    if right_eff_norm is not None and left_req_norm is not None and right_eff_norm == left_req_norm:
        return False, "model_alias_collision"
    if left_eff_norm is None and right_eff_norm is None and (left_req_norm is None or right_req_norm is None):
        return False, "effective_model_unverified"
    return True, "distinct_verified_models"


def model_qualification_record(
    *,
    provider: str,
    configured_model: str | None = None,
    authorized_models: Sequence[str] = (),
    available_models: Sequence[str] = (),
    requested_model: str | None = None,
    verified_effective_model: str | None = None,
    failure_reason: str | None = None,
) -> dict[str, object]:
    """Structured record distinguishing configured, authorized, available, requested, and effective models."""
    auth_set = list(dict.fromkeys(m for m in authorized_models if isinstance(m, str) and m))
    avail_set = list(dict.fromkeys(m for m in available_models if isinstance(m, str) and m))
    active = requested_model or configured_model
    is_authorized = active is not None and (not auth_set or active in auth_set)
    is_available = active is not None and active in avail_set
    return {
        "provider": provider,
        "configured_model": configured_model,
        "authorized_model": active if is_authorized else None,
        "available_model": active if is_available else None,
        "requested_model": requested_model,
        "verified_effective_model": verified_effective_model,
        "effective_model_verified": bool(verified_effective_model),
        "failure_reason": failure_reason,
        "failure_scope": failure_scope(failure_reason),
    }


def _discover_agy_models(executable: str, timeout_seconds: float) -> dict[str, object]:
    checked_at = time.time()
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


def discover_provider_models(
    provider: str,
    command: Sequence[str] | None = None,
    *,
    timeout_seconds: float = 15.0,
) -> dict[str, object]:
    """Read-only, non-billable discovery of account-available models where provider CLI supports it."""
    checked_at = time.time()
    name = provider.strip().casefold()
    if name == "agy":
        exe = command[0] if command else shutil.which("agy")
        if not exe:
            return {
                "provider": provider,
                "status": "PROVIDER_UNAVAILABLE",
                "source": "cli:agy_models",
                "available_models": [],
                "checked_at": checked_at,
            }
        return _discover_agy_models(exe, timeout_seconds)
    if name in {"codex", "claude", "grok"}:
        return {
            "provider": provider,
            "status": "DISCOVERY_UNSUPPORTED",
            "source": "operator_or_live_qualification_required",
            "available_models": [],
            "checked_at": checked_at,
        }
    return {
        "provider": provider,
        "status": "DISCOVERY_UNSUPPORTED",
        "source": "none",
        "available_models": [],
        "checked_at": checked_at,
    }


_MODEL_USAGE_COUNT_KEYS = frozenset({
    "inputTokens", "outputTokens", "input_tokens", "output_tokens",
    "cacheReadInputTokens", "cacheCreationInputTokens", "modelCalls",
})


def _model_usage_single_model(envelope: Mapping[str, object]) -> str | None:
    """Extract the single verified effective model key from a provider `modelUsage` map, or None if absent/ambiguous."""
    raw = envelope.get("modelUsage")
    if not isinstance(raw, dict) or len(raw) != 1:
        return None
    (model_key, stats), = raw.items()
    if not isinstance(model_key, str) or not isinstance(stats, dict) or not stats:
        return None
    present_counts = [stats[key] for key in _MODEL_USAGE_COUNT_KEYS if key in stats]
    if not present_counts or not all(type(v) is int and v >= 0 for v in present_counts) or not any(v > 0 for v in present_counts):
        return None
    return safe_model_id(model_key)


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


_POSITIVE_PROVENANCE = frozenset({"provider", "provider_reported"})


def _provenance_allows_model(prov: object) -> bool:
    """When a `provenance` key is present, it must positively substantiate model identity (null fails closed)."""
    if isinstance(prov, str):
        return prov.strip().casefold() in _POSITIVE_PROVENANCE
    if isinstance(prov, dict):
        if "model" not in prov:
            return False  # explicit provenance map must substantiate model identity
        val = prov["model"]
        return val is True or (isinstance(val, str) and val.strip().casefold() in _POSITIVE_PROVENANCE)
    return False


def _is_provider_telemetry_envelope(obj: object) -> bool:
    if not isinstance(obj, dict) or not isinstance(obj.get("usage"), dict):
        return False
    event_type = obj.get("type")
    if isinstance(event_type, str) and event_type in {"result", "turn.completed"}:
        return True
    # Headless CLI JSON result envelopes (e.g. grok --output-format json) carry non-empty stopReason + sessionId/requestId + modelUsage.
    has_stop = _nonempty_str(obj.get("stopReason")) or _nonempty_str(obj.get("stop_reason"))
    has_session = (
        _nonempty_str(obj.get("sessionId"))
        or _nonempty_str(obj.get("session_id"))
        or _nonempty_str(obj.get("requestId"))
    )
    has_model_usage = isinstance(obj.get("modelUsage"), dict) and bool(obj.get("modelUsage"))
    return has_stop and has_session and has_model_usage


def _has_raw_model_field(envelope: Mapping[str, object]) -> bool:
    usage = envelope.get("usage")
    if isinstance(usage, dict) and any(k in usage for k in ("model", "model_id")):
        return True
    return any(k in envelope for k in ("model", "model_id"))


def _model_provenance_denied(envelope: Mapping[str, object]) -> bool:
    """Return True when the envelope or usage block denies, nullifies, or fails to substantiate model provenance."""
    usage = envelope.get("usage")
    if isinstance(usage, dict) and usage.get("reported") is False:
        return True
    for container in (envelope, usage):
        if isinstance(container, dict) and "provenance" in container and not _provenance_allows_model(container.get("provenance")):
            return True
    return False


def _envelope_raw_model(envelope: Mapping[str, object]) -> str | None:
    """Read a consistent model ID from usage/envelope only after provenance has been validated."""
    usage = envelope.get("usage")
    found: list[str] = []
    for container in (usage, envelope):
        if not isinstance(container, dict):
            continue
        for key in ("model", "model_id"):
            if key in container:
                val = container.get(key)
                if not isinstance(val, str):
                    return None
                safe = safe_model_id(val)
                if safe is None:
                    return None
                found.append(safe)
    if not found:
        return None
    unique = {m.casefold() for m in found}
    return found[0] if len(unique) == 1 else None


def _is_candidate_telemetry_event(obj: object) -> bool:
    """True for typed result/turn events or headless CLI result objects, even when usage is missing or null."""
    if not isinstance(obj, dict):
        return False
    event_type = obj.get("type")
    if isinstance(event_type, str) and event_type in {"result", "turn.completed"}:
        return True
    has_stop = _nonempty_str(obj.get("stopReason")) or _nonempty_str(obj.get("stop_reason"))
    has_session = (
        _nonempty_str(obj.get("sessionId"))
        or _nonempty_str(obj.get("session_id"))
        or _nonempty_str(obj.get("requestId"))
    )
    return has_stop and has_session


def _strict_json_objects(text: str) -> tuple[list[dict[str, object]], bool]:
    """Decode top-level JSON objects from whole-document or JSONL provider output, flagging duplicate keys.

    Top-level JSON arrays are skipped whole; malformed top-level JSON objects/arrays fail closed immediately.
    """
    duplicate_detected = False

    def _no_dupes(pairs: list[tuple[str, object]]) -> dict[str, object]:
        nonlocal duplicate_detected
        out: dict[str, object] = {}
        for key, value in pairs:
            if key in out:
                duplicate_detected = True
            out[key] = value
        return out

    def _reject_constant(token: str) -> object:
        raise ValueError(f"non-JSON constant: {token}")

    decoder = json.JSONDecoder(object_pairs_hook=_no_dupes, parse_constant=_reject_constant)
    objects: list[dict[str, object]] = []
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        if text[index] in "{[":
            try:
                parsed, end = decoder.raw_decode(text, index)
            except (json.JSONDecodeError, ValueError, RecursionError):
                return [], True
            if isinstance(parsed, dict):
                objects.append(parsed)
            index = max(end, index + 1)
        else:
            nl = text.find("\n", index)
            index = length if nl < 0 else nl + 1
    return objects, duplicate_detected


_CODEX_CLI_BANNER_RE = re.compile(r"^OpenAI Codex v\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?$")
_CODEX_CLI_DIVIDER = "--------"
_CODEX_STDERR_DENIAL_MARKERS = (
    "model_not_found",
    "model_not_in_accessible_catalog",
    "defaulting to fallback model",
)


def _extract_codex_cli_header_model(stderr: str) -> tuple[str | None, bool]:
    """Return (verified_model, failed_closed) from the bounded Codex CLI startup header on stderr
    strictly before the transcript begins (`user`/`codex`/`assistant`).

    Returns `(model, False)` when a single valid Codex CLI header is present, `(None, False)` when
    stderr contains no Codex CLI header or denial markers, and `(None, True)` when a Codex header is
    malformed/conflicting or stderr contains model-denial markers (forcing callers to fail closed).
    """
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
            break  # never parse anything from prompt or model transcript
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
                    return None, True  # unclosed header ran into transcript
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


def extract_verified_effective_model(stdout: str, stderr: str = "", *, provider: str | None = None) -> str | None:
    """Extract a verified effective model ID from structured provider result/turn telemetry envelopes
    on stdout, or from a bounded Codex CLI startup header on stderr when running Codex and stdout
    carries no telemetry.

    Checks denial and model consistency across ALL candidate telemetry events (typed or headless, even with
    missing/null usage) before extraction, and fails closed on duplicate JSON object keys or stderr
    denial/conflict markers.
    """
    objects, has_duplicate_keys = _strict_json_objects(stdout)
    if has_duplicate_keys:
        return None
    allow_codex_header = provider is None or provider.casefold() == "codex"
    codex_stderr_model, codex_stderr_failed = (
        _extract_codex_cli_header_model(stderr) if allow_codex_header else (None, False)
    )
    if codex_stderr_failed:
        return None
    typed_extra_models: list[str] = []
    saw_telemetry_candidate = False
    for obj in objects:
        if _is_candidate_telemetry_event(obj):
            saw_telemetry_candidate = True
            if _model_provenance_denied(obj):
                return None
            if not _is_provider_telemetry_envelope(obj):
                raw_present = _has_raw_model_field(obj)
                mu_present = "modelUsage" in obj
                if raw_present or mu_present:
                    raw_m = _envelope_raw_model(obj) if raw_present else None
                    if raw_present and raw_m is None:
                        return None
                    mu_m = _model_usage_single_model(obj) if mu_present else None
                    if mu_present and mu_m is None:
                        return None
                    if raw_m is not None and mu_m is not None and raw_m.casefold() != mu_m.casefold():
                        return None
                    resolved_extra = raw_m or mu_m
                    if resolved_extra is not None:
                        typed_extra_models.append(resolved_extra)
    envelopes = [o for o in objects if _is_provider_telemetry_envelope(o)]
    if not envelopes:
        if saw_telemetry_candidate:
            return None
        return codex_stderr_model
    models: list[str] = list(typed_extra_models)
    for env in envelopes:
        if _model_provenance_denied(env):
            return None
        raw_present = _has_raw_model_field(env)
        usage_model = _envelope_raw_model(env) if raw_present else None
        if raw_present and usage_model is None:
            return None  # malformed/conflicting raw model field fails closed
        model_usage_present = "modelUsage" in env
        mu_model = _model_usage_single_model(env) if model_usage_present else None
        if model_usage_present and mu_model is None:
            return None  # ambiguous or malformed modelUsage fails closed
        if usage_model is not None and mu_model is not None and usage_model.casefold() != mu_model.casefold():
            return None  # conflicting model attestations fail closed
        resolved = usage_model or mu_model
        if resolved is None:
            return None
        models.append(resolved)
    unique = {m.casefold() for m in models}
    if len(unique) != 1:
        return None
    stdout_model = models[0]
    if codex_stderr_model is not None and codex_stderr_model.casefold() != stdout_model.casefold():
        return None
    return stdout_model
