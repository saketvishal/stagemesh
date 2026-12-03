"""Read-only inspection of operator-supplied provider model metadata."""

from __future__ import annotations

import json
import re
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
