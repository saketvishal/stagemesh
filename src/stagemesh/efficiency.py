"""Honest, bounded measurement of how much work delivery costs, and budgets that stop blind repetition.

What is recorded (all as small audit events; nothing here stores prompts, provider output, secrets or client content):

* `provider.call`    one per provider invocation: task, candidate, provider, purpose (`implementation`, `remediation`, `review`,
                     `diagnosis`), outcome, a short normalized failure class, duration, and the usage the provider itself reported.
* `stage.transition` one per lifecycle stage change of a task.

Everything else a report needs is already in the ledger: executions (stage, actor, timing), validation evidence
(`validation_reuse` says which checks ran and which were reused), the window journal and the delivery events.

Usage honesty: a provider that does not report usage yields `reported: false` and `null` counts. Unknown is never stored or summed
as zero; totals say how many calls were unknown. Counts are labelled `unit: "tokens"` and stored under `input` / `output` /
`cached_input` (the audit redactor masks any key that contains the word for a credential, so a literal key would be lost).

Budgets are enforced only at safe stage boundaries (before the next stage starts or the next wave is admitted) and are derived from
the ledger, so they survive new windows and restarts. A fresh start by the operator (`retry-task`, rebind, rebaseline) resets a
task's own counters; the window budget is scoped to the window by time.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Context, Decimal, InvalidOperation
from functools import reduce
from pathlib import Path
from typing import Any

from .activity import RETRY_STATES
from .activity_periods import task_blocked_intervals
from .audit import record_audit
from .domain import ExecutionKind
from .persistence import RETRY_EVENT_KINDS, Store
from .redaction import redact_mapping, redact_output

PROVIDER_CALL = "provider.call"
STAGE_TRANSITION = "stage.transition"
PURPOSES = (
    "diagnosis", "implementation", "remediation", "review", "research",
    "planning_planner", "planning_planner_revision", "planning_challenger", "planning_challenger_migration",
)
PURPOSE_NOTE = "Recorded purpose only; historical receipts coerced to implementation cannot be reclassified."
BUDGET_EXHAUSTED = "task.budget_exhausted"
OPERATOR_OBSERVATION = "efficiency.operator_observation"
_OBSERVATION_CHECKPOINT = "efficiency.operator_observation_checkpoint"
_OBSERVATION_LIMIT = 1000
_OBSERVATION_BYTES = 8192
_OBSERVATION_RECEIPT_BYTES = 3 * _OBSERVATION_BYTES + 128
_ENTRY_ID = re.compile(r"[0-9a-f]{32}")
_CITATION = re.compile(r"[0-9a-f]{64}")
_OBSERVATION_DECIMAL = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?")
_OBSERVATION_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")
_OBSERVATION_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_OBSERVATION_CURRENCY = re.compile(r"[A-Z]{3}")
_PERIOD_OBSERVATION_UNITS = {
    "subscription_spend": ("currency", _OBSERVATION_CURRENCY),
    "api_billed_amount": ("currency", _OBSERVATION_CURRENCY),
    "purchased_credit_usage": ("unit", re.compile("credits")),
}
_BILLING_STATEMENT_LABELS = {
    "api_billed_amount": "API billed amount",
    "purchased_credit_usage": "purchased credits used",
}

_SPACE = re.compile(r"\s+")
_DIGITS = re.compile(r"\d+")
_HEX = re.compile(r"\b[0-9a-f]{7,40}\b")


# --- usage ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Usage:
    """Provider-reported telemetry. `None` means unavailable; it is never treated as zero.

    Cost is accepted only as a decimal string (or integer) paired with a bounded
    currency identifier.  Floats are deliberately rejected because their source
    precision cannot be recovered.  Identity fields are provider receipts, not
    locally inferred model or subscription claims.
    """

    input: int | None = None
    output: int | None = None
    cached_input: int | None = None
    requests: int | None = None
    cost_amount: str | None = None
    cost_currency: str | None = None
    model: str | None = None
    runtime: str | None = None
    provider_execution_id: str | None = None

    @property
    def reported(self) -> bool:
        return any(value is not None for value in (self.input, self.output, self.cached_input))

    @property
    def telemetry_reported(self) -> bool:
        return (
            self.reported
            or self.requests is not None
            or self.cost_amount is not None
            or any(value is not None for value in (self.model, self.runtime, self.provider_execution_id))
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "input": self.input,
            "output": self.output,
            "cached_input": self.cached_input,
            "unit": "tokens",
            "reported": self.reported,
            "requests": self.requests,
            "cost": (
                None
                if self.cost_amount is None or self.cost_currency is None
                else {"amount": self.cost_amount, "currency": self.cost_currency, "reported": True}
            ),
            "identity": {
                "model": self.model,
                "runtime": self.runtime,
                "provider_execution_id": self.provider_execution_id,
            },
            "telemetry_reported": self.telemetry_reported,
            "provenance": {
                name: "PROVIDER_REPORTED" if value is not None else "UNAVAILABLE"
                for name, value in {
                    "input": self.input, "output": self.output, "cached_input": self.cached_input,
                    "requests": self.requests,
                    "cost": self.cost_amount if self.cost_currency is not None else None,
                    "model": self.model, "runtime": self.runtime,
                    "provider_execution_id": self.provider_execution_id,
                }.items()
            },
        }


_INPUT_KEYS = ("input_tokens", "prompt_tokens", "input")
_OUTPUT_KEYS = ("output_tokens", "completion_tokens", "output")
_CACHED_KEYS = ("cached_input_tokens", "cache_read_input_tokens", "cached_tokens")
_REQUEST_KEYS = ("requests", "request_count")
_CURRENCY = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,15}$")
_DECIMAL_AMOUNT = re.compile(r"^(?:0|[1-9]\d*)(?:\.\d+)?$")
_PROVIDER_AMOUNT_LENGTH = 80
# A turn subtotal can combine the full integer and fractional widths, plus carry from a bounded list.
_RECEIPT_AMOUNT_LENGTH = 2 * _PROVIDER_AMOUNT_LENGTH + 20
_IDENTITY = re.compile(r"^[^\x00-\x1f\x7f]{1,160}$")


def _provider_reported_field(source: dict[str, Any], field: str) -> bool:
    """Historical receipts predate provenance. Explicit maps must substantiate each field."""
    if "provenance" not in source:
        return True
    provenance = source["provenance"]
    return isinstance(provenance, dict) and provenance.get(field) == "PROVIDER_REPORTED"


def _reported_count(source: dict[str, Any], field: str, names: tuple[str, ...]) -> int | None:
    if not _provider_reported_field(source, field):
        return None
    for name in names:
        value = source.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _bounded_identity(source: dict[str, Any], *names: str) -> str | None:
    for name in names:
        value = source.get(name)
        if isinstance(value, str) and _IDENTITY.fullmatch(value):
            return value
    return None


def _reported_identity(source: dict[str, Any], envelope: dict[str, Any], field: str, *names: str) -> str | None:
    if not _provider_reported_field(source, field):
        return None
    inner = _bounded_identity(source, *names)
    outer = _bounded_identity(envelope, *names) if _provider_reported_field(envelope, field) else None
    if inner is not None and "provenance" in source:
        if outer is not None and "provenance" in envelope and outer != inner:
            return None
        return inner
    return outer or inner


def _cost_is_reported(source: dict[str, Any], cost: object) -> bool:
    return _provider_reported_field(source, "cost") and (
        not isinstance(cost, dict) or cost.get("reported", True) is True
    )


def _reported_cost(source: dict[str, Any]) -> tuple[str | None, str | None]:
    raw_cost = source.get("cost")
    if not _cost_is_reported(source, raw_cost):
        return None, None
    if isinstance(raw_cost, dict):
        raw_amount = raw_cost.get("amount")
        raw_currency = raw_cost.get("currency")
    else:
        raw_amount = source.get("cost_amount")
        raw_currency = source.get("cost_currency")
    if isinstance(raw_amount, bool) or not isinstance(raw_amount, (str, int)):
        return None, None
    rendered_amount = str(raw_amount)
    if len(rendered_amount) > _PROVIDER_AMOUNT_LENGTH or not _DECIMAL_AMOUNT.fullmatch(rendered_amount):
        return None, None
    if not isinstance(raw_currency, str) or not _CURRENCY.fullmatch(raw_currency):
        return None, None
    try:
        amount = Decimal(rendered_amount)
    except InvalidOperation:
        return None, None
    if not amount.is_finite() or amount < 0:
        return None, None
    return format(amount, "f"), raw_currency.upper()


def _usage_from(obj: Any, envelope: Any = None) -> Usage | None:
    outer = envelope if isinstance(envelope, dict) else {}
    explicit_envelope = "usage" in outer and "provenance" in outer
    if not isinstance(obj, dict):
        return Usage() if explicit_envelope else None
    # The usage map classifies the receipt fields. Envelope provenance also gates envelope identity aliases.
    reported_tokens = obj if obj.get("reported", True) is True else {}
    amount, currency = _reported_cost(obj)
    usage = Usage(
        _reported_count(reported_tokens, "input", _INPUT_KEYS),
        _reported_count(reported_tokens, "output", _OUTPUT_KEYS),
        _reported_count(reported_tokens, "cached_input", _CACHED_KEYS),
        _reported_count(obj, "requests", _REQUEST_KEYS),
        amount,
        currency,
        _reported_identity(obj, outer, "model", "model", "model_id"),
        _reported_identity(obj, outer, "runtime", "runtime", "runtime_name"),
        _reported_identity(obj, outer, "provider_execution_id", "execution_id", "run_id"),
    )
    cost = obj.get("cost")
    explicit = (
        "reported" in obj or "provenance" in obj or explicit_envelope
        or (isinstance(cost, dict) and "reported" in cost)
    )
    # Keep an explicit unreported final result authoritative over earlier totals.
    return usage if usage.telemetry_reported or explicit else None


def _consistent_identity(items: list[Usage], name: str) -> str | None:
    values = {getattr(item, name) for item in items}
    return next(iter(values)) if len(values) == 1 and None not in values else None


def _add_cost(left: Decimal, right: Decimal) -> Decimal:
    # Retain the widest integer and fractional positions with one extra digit for a carry.
    leftmost = max(left.adjusted(), right.adjusted())
    rightmost = min(int(left.as_tuple().exponent), int(right.as_tuple().exponent))
    return Context(prec=leftmost - rightmost + 2).add(left, right)


def _sum_turn_usage(turns: list[Usage]) -> Usage:
    def total(name: str) -> int | None:
        values = [getattr(item, name) for item in turns]
        return sum(values) if values and all(value is not None for value in values) else None

    costs = [(item.cost_amount, item.cost_currency) for item in turns]
    complete_costs = all(amount is not None and currency is not None for amount, currency in costs)
    currencies = {currency for _amount, currency in costs if currency is not None}
    amount = None
    currency = None
    if complete_costs and len(currencies) == 1:
        amount = format(reduce(_add_cost, (Decimal(str(value)) for value, _currency in costs), Decimal(0)), "f")
        currency = next(iter(currencies))
    return Usage(
        total("input"),
        total("output"),
        total("cached_input"),
        total("requests"),
        amount,
        currency,
        _consistent_identity(turns, "model"),
        _consistent_identity(turns, "runtime"),
        _consistent_identity(turns, "provider_execution_id"),
    )


def _json_objects(text: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            value = json.loads(stripped)
            if isinstance(value, dict):
                return [value]
        except ValueError:
            pass
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                found.append(value)
    return found


def extract_usage(stdout: str, stderr: str = "") -> Usage:
    """Usage a provider reported in its own structured output; `Usage()` (unknown) when it reported none or the shape is ambiguous.

    Three shapes are understood, each unambiguous about aggregation: a final `result` object with a `usage` block (the total), a
    stream of `turn.completed` events each with a `usage` block (summed), and a single object carrying a `usage` block. Anything
    else - several unlabelled usage blocks, free text such as "tokens used: 12k" - is reported as unknown rather than guessed.
    """
    objects = _json_objects(stdout)
    results = [_usage_from(o.get("usage"), o) for o in objects if o.get("type") == "result" and "usage" in o]
    results = [u for u in results if u is not None]
    if results:
        return results[-1]
    turns = [_usage_from(o.get("usage"), o) or Usage() for o in objects if o.get("type") == "turn.completed"]
    if turns:
        return _sum_turn_usage(turns)
    blocks = [u for o in objects if (u := _usage_from(o.get("usage"), o)) is not None]
    return blocks[0] if len(blocks) == 1 else Usage()


_local = threading.local()


def note_call_usage(usage: Usage) -> None:
    """Called by a provider adapter on the calling thread right after its subprocess ends."""
    _local.usage = usage


def take_call_usage() -> Usage:
    """The usage the adapter noted for the call this thread just made (unknown if it noted none); clears it either way."""
    usage = getattr(_local, "usage", None)
    _local.usage = None
    return usage if isinstance(usage, Usage) else Usage()


# --- recording -----------------------------------------------------------------------------------------------------------------


def failure_class(reason: str | None) -> str | None:
    """A short, normalized, secret-free label so equivalent failures compare equal across candidates and windows."""
    if not reason:
        return None
    text = _HEX.sub("<sha>", str(reason))
    text = _DIGITS.sub("#", text)
    return _SPACE.sub(" ", text).strip().casefold()[:80] or None


def _valid_duration(value: object) -> float | None:
    try:
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            return float(value)
    except OverflowError:
        pass
    return None


def provider_purpose(value: object) -> str:
    """Preserve only known producer roles; unknown history cannot establish implementation."""
    return value if isinstance(value, str) and value in PURPOSES else "unknown"


def record_provider_call(
    store: Store,
    *,
    task_id: str,
    purpose: str,
    provider: str,
    outcome: str,
    duration_seconds: float | None,
    candidate_sha: str | None = None,
    reason: str | None = None,
    usage: Usage | None = None,
) -> None:
    """Record one provider invocation. Never raises: measurement must not change what it measures."""
    purpose = provider_purpose(purpose)
    duration = _valid_duration(duration_seconds)
    try:
        record_audit(store, PROVIDER_CALL, {
            "task_id": task_id, "candidate_sha": candidate_sha, "provider": provider[:80], "purpose": purpose, "outcome": outcome,
            "failure_class": None if outcome == "succeeded" else failure_class(reason),
            "duration_seconds": None if duration is None else round(duration, 3),
            "usage": (usage or Usage()).to_dict(),
        })
    except Exception:  # noqa: BLE001, S110 - measurement must never change provider execution
        pass


class CallRecorder:
    """Times one provider invocation and records it once, whichever way it ends. Used by every executor that spawns a provider."""

    def __init__(self, store: Store, task_id: str, purpose: str, provider: str):
        self.store, self.task_id, self.purpose, self.provider = store, task_id, purpose, provider
        self.usage = Usage()
        self._started = time.monotonic()
        self._done = False

    def observe(self, stdout: str, stderr: str = "") -> None:
        self.usage = extract_usage(stdout, stderr)

    def finish(self, outcome: str, reason: str | None = None, candidate: str | None = None) -> None:
        if self._done:
            return
        self._done = True
        record_provider_call(
            self.store, task_id=self.task_id, purpose=self.purpose, provider=self.provider, outcome=outcome, reason=reason,
            candidate_sha=candidate, duration_seconds=time.monotonic() - self._started, usage=self.usage,
        )


# --- reading -------------------------------------------------------------------------------------------------------------------


def _loads(raw: object) -> dict[str, Any]:
    try:
        value = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _since_reset(store: Store, task_id: str) -> float:
    from .diagnosis import _last_reset

    try:
        return float(_last_reset(store, task_id))
    except Exception:  # noqa: BLE001
        return 0.0


def provider_calls(store: Store, task_id: str, since: float = 0.0, until: float | None = None) -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT payload, created_at FROM audit_events WHERE event_type=? AND json_extract(payload, '$.task_id') = ? AND created_at>=? "
        "AND (? IS NULL OR created_at<=?) ORDER BY created_at, rowid",
        (PROVIDER_CALL, task_id, since, until, until),
    ).fetchall()
    calls = [{**_loads(row["payload"]), "at": float(row["created_at"])} for row in rows]
    for call in calls:
        call["purpose"] = provider_purpose(call.get("purpose"))
    return calls


def equivalent_failure_streak(calls: list[dict[str, Any]]) -> tuple[int, str | None]:
    """How many of the most recent calls failed the same way with no success between them, and that failure class."""
    streak, signature = 0, None
    for call in reversed(calls):
        if call.get("outcome") == "succeeded":
            break
        current = call.get("failure_class") or call.get("outcome")
        if signature is None:
            signature = current
        if current != signature:
            break
        streak += 1
    return streak, signature


def _recorded_usage(call: dict[str, Any]) -> dict[str, Any]:
    value = call.get("usage")
    return value if isinstance(value, dict) else {}


def usage_totals(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals over reported telemetry only; unknown fields are never converted to zero.

    Currency totals stay separated.  A mixed-currency report therefore cannot be
    mistaken for one comparable monetary total.
    """
    totals: dict[str, int | None] = {"input": None, "output": None, "cached_input": None}
    token_reported = 0
    field_reported = {name: 0 for name in totals}
    request_total: int | None = None
    request_reported = 0
    costs: dict[str, Decimal] = {}
    cost_reported = 0
    for call in calls:
        usage = _recorded_usage(call)
        if usage.get("reported") is True:
            any_count_reported = False
            for name in totals:
                count = _reported_count(usage, name, (name,))
                if count is None:
                    continue
                field_reported[name] += 1
                totals[name] = (totals[name] or 0) + count
                any_count_reported = True
            token_reported += any_count_reported
        requests = _reported_count(usage, "requests", ("requests",))
        if requests is not None:
            request_reported += 1
            request_total = (request_total or 0) + requests
        cost = usage.get("cost")
        if isinstance(cost, dict) and _cost_is_reported(usage, cost):
            currency = cost.get("currency")
            amount = cost.get("amount")
            rendered_amount = str(amount)
            if len(rendered_amount) > _RECEIPT_AMOUNT_LENGTH or not _DECIMAL_AMOUNT.fullmatch(rendered_amount):
                continue
            try:
                decimal_amount = Decimal(rendered_amount)
            except (InvalidOperation, ValueError):
                continue
            if (
                isinstance(currency, str)
                and _CURRENCY.fullmatch(currency)
                and decimal_amount.is_finite()
                and decimal_amount >= 0
            ):
                cost_reported += 1
                key = currency.upper()
                costs[key] = _add_cost(costs.get(key, Decimal(0)), decimal_amount)
    cost_rows = [
        {"currency": currency, "amount": format(amount, "f")}
        for currency, amount in sorted(costs.items())
    ]
    return {
        **totals,
        "unit": "tokens",
        "calls_reporting": token_reported,
        "calls_unknown": len(calls) - token_reported,
        "field_coverage": {
            name: {"calls_reporting": count, "calls_unknown": len(calls) - count}
            for name, count in field_reported.items()
        },
        "requests": request_total,
        "request_calls_reporting": request_reported,
        "request_calls_unknown": len(calls) - request_reported,
        "costs": cost_rows,
        "cost_calls_reporting": cost_reported,
        "cost_calls_unknown": len(calls) - cost_reported,
        "cost_comparable": len(cost_rows) == 1,
    }


def invocation_elapsed(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize local invocation durations; concurrent durations are not wall time."""
    samples = []
    for call in calls:
        value = _valid_duration(call.get("duration_seconds"))
        if value is not None:
            samples.append(value)
    samples.sort()
    count = len(samples)
    try:
        total = math.fsum(samples) if samples else None
    except OverflowError:
        total = None
    median = None
    if count >= 2:
        median = samples[count // 2] if count % 2 else samples[count // 2 - 1] / 2 + samples[count // 2] / 2
    return {
        "sample_count": count, "missing_count": len(calls) - count, "sum_seconds": total,
        "p50_seconds": median, "p95_seconds": samples[(95 * count + 99) // 100 - 1] if count >= 20 else None,
        "minimum_samples": {"p50": 2, "p95": 20}, "p95_method": "nearest_rank",
        "source": "recorded_invocation_duration", "window_basis": "receipt_recorded_at",
        "note": "sum of observed invocation durations, not wall time; missing durations and unrepresentable sums are unknown",
    }


def _finite_timestamp(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _execution_sample(row: sqlite3.Row, until: float | None) -> tuple[float | None, str | None]:
    if row["kind"] not in tuple(ExecutionKind):
        return None, "unknown_kind"
    status = row["status"]
    if status not in ("SUCCEEDED", "FAILED"):
        return None, "running" if status == "RUNNING" else "unknown_status"
    finished = _finite_timestamp(row["updated_at"])
    if finished is None:
        return None, "invalid_finish"
    if finished < row["started_at"]:
        return None, "inverted_timestamps"
    if until is not None and finished > until:
        return None, "unfinished_at_cutoff"
    duration = _valid_duration(finished - row["started_at"])
    return duration, "unrepresentable_duration" if duration is None else None


def _execution_summary(records: list[tuple[str, float | None, str | None]]) -> dict[str, Any]:
    summary = invocation_elapsed([{"duration_seconds": duration} for _kind, duration, _reason in records])
    reasons: dict[str, int] = {}
    for _kind, _duration, reason in records:
        if reason is not None:
            reasons[reason] = reasons.get(reason, 0) + 1
    return {
        **summary, "selected_count": len(records), "missing_reasons": reasons,
        "source": "recorded_execution_lifecycle_elapsed", "window_basis": "execution_started_at",
        "note": "sum of observed execution lifecycle durations, not overall wall time or provider process runtime; "
                "concurrent intervals overlap, recovery terminalization may include delay, and inter-stage waiting is absent; "
                "no samples or an unrepresentable sum remains unknown",
    }


def recent_validation_elapsed(rows: list[sqlite3.Row]) -> dict[str, Any]:
    """Summarize the caller's bounded list of validation execution updates."""
    records = []
    for row in rows:
        sample = (None, "invalid_start") if _finite_timestamp(row["started_at"]) is None else _execution_sample(row, None)
        records.append(("VALIDATION", *sample))
    return {**_execution_summary(records), "window_basis": "most_recent_validation_execution_updates"}


def execution_elapsed(store: Store, task_ids: list[str], since: float, until: float | None) -> dict[str, Any]:
    """Read the execution-start cohort; invalid starts cannot be assigned to its window."""
    records: list[tuple[str, float | None, str | None]] = []
    unassignable = 0
    for task_id in dict.fromkeys(task_ids):
        for row in store.conn.execute(
            "SELECT kind,status,started_at,updated_at FROM executions WHERE task_id=? ORDER BY rowid", (task_id,),
        ):
            started = _finite_timestamp(row["started_at"])
            if started is None:
                unassignable += 1
                continue
            if started < since or (until is not None and started > until):
                continue
            kind = str(row["kind"]) if row["kind"] in tuple(ExecutionKind) else "UNKNOWN"
            records.append((kind, *_execution_sample(row, until)))
    return {
        **_execution_summary(records), "unassignable_start_count": unassignable,
        "by_kind": [
            {"kind": kind, **_execution_summary([record for record in records if record[0] == kind])}
            for kind in sorted({record[0] for record in records})
        ],
    }


def _validation_seconds(summary: dict[str, Any]) -> float | None:
    for group in summary["by_kind"]:
        if group["kind"] == "VALIDATION":
            value = group["sum_seconds"]
            return None if value is None else round(value, 3)
    return None


def _receipt_label(value: object) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,127}", value):
        return None
    if "://" in value or re.match(r"^[A-Za-z]:/", value) or redact_output(value) != value:
        return None
    return value


def _receipt_model(call: dict[str, Any]) -> str | None:
    usage = _recorded_usage(call)
    if not _provider_reported_field(usage, "model"):
        return None
    identity = usage.get("identity")
    return _receipt_label(identity.get("model")) if isinstance(identity, dict) else None


def _usage_summary(calls: list[dict[str, Any]]) -> dict[str, Any]:
    return {"provider_attempts": len(calls), "usage": usage_totals(calls), "invocation_elapsed": invocation_elapsed(calls)}


def _grouped_usage(calls: list[dict[str, Any]], field: str, label: str) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for call in calls:
        value = call.get(field)
        if field == "model":
            value = _receipt_model(call)
        elif field == "provider":
            value = _receipt_label(value)
        groups.setdefault(str(value) if value is not None else "unknown", []).append(call)
    return [{label: key, **_usage_summary(group)} for key, group in sorted(groups.items())]


def _provider_model_role_usage(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str | None, str | None, str], list[dict[str, Any]]] = {}
    for call in calls:
        key = (_receipt_label(call.get("provider")), _receipt_model(call), provider_purpose(call.get("purpose")))
        groups.setdefault(key, []).append(call)
    return [
        {"provider": provider, "model": model, "role": role, **_usage_summary(groups[provider, model, role])}
        for provider, model, role in sorted(groups, key=lambda key: (key[0] or "", key[1] or "", key[2]))
    ]


def _objective_tasks(store: Store) -> dict[str, set[str]]:
    objectives: dict[str, set[str]] = {}
    for row in store.conn.execute("SELECT id,payload FROM objectives ORDER BY id"):
        payload = _loads(row["payload"])
        tasks = payload.get("tasks")
        if not isinstance(tasks, list):
            continue
        task_ids = {
            str(item["id"])
            for item in tasks
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
        }
        if task_ids:
            objectives[str(row["id"])] = task_ids
    return objectives


# --- budgets -------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BudgetPolicy:
    """Limits checked at stage boundaries. `None` disables a limit."""

    max_provider_calls_per_task: int | None = 30
    max_equivalent_failures: int | None = 5
    max_provider_calls_per_window: int | None = None
    max_reported_usage_per_task: int | None = None  # input + output reported by providers; unknown calls are not counted

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}

    @classmethod
    def from_config(cls, budgets: Any) -> BudgetPolicy:
        return cls(**{name: getattr(budgets, name) for name in cls.__dataclass_fields__})


@dataclass(frozen=True)
class BudgetVerdict:
    exceeded: str  # "equivalent_failures" | "provider_calls" | "reported_usage" | "window_provider_calls"
    detail: str
    observed: int
    limit: int


def check_task_budget(store: Store, task_id: str, policy: BudgetPolicy) -> BudgetVerdict | None:
    """Called between stages, never during one. Counts everything since the task's last fresh start, across windows and restarts."""
    calls = provider_calls(store, task_id, _since_reset(store, task_id))
    if policy.max_equivalent_failures:
        streak, signature = equivalent_failure_streak(calls)
        if streak >= policy.max_equivalent_failures:
            return BudgetVerdict(
                "equivalent_failures",
                f"{streak} consecutive provider calls failed the same way ({signature}); a further identical attempt would repeat the loop",
                streak, policy.max_equivalent_failures,
            )
    if policy.max_provider_calls_per_task and len(calls) >= policy.max_provider_calls_per_task:
        return BudgetVerdict("provider_calls", f"{len(calls)} provider calls since the task's last fresh start", len(calls), policy.max_provider_calls_per_task)
    if policy.max_reported_usage_per_task:
        totals = usage_totals(calls)
        spent = (totals["input"] or 0) + (totals["output"] or 0)
        if spent >= policy.max_reported_usage_per_task:
            return BudgetVerdict(
                "reported_usage", f"{spent} units of provider-reported usage ({totals['calls_unknown']} call(s) reported none and are not counted)",
                spent, policy.max_reported_usage_per_task,
            )
    return None


def check_window_budget(store: Store, since: float, policy: BudgetPolicy) -> BudgetVerdict | None:
    if not policy.max_provider_calls_per_window:
        return None
    row = store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type=? AND created_at>=?", (PROVIDER_CALL, since)).fetchone()
    count = int(row[0])
    if count >= policy.max_provider_calls_per_window:
        return BudgetVerdict("window_provider_calls", f"{count} provider calls in this window", count, policy.max_provider_calls_per_window)
    return None


def block_reason(task_id: str, verdict: BudgetVerdict) -> str:
    return (
        f"budget_exhausted ({verdict.exceeded}): {verdict.detail}; limit {verdict.limit}. Stopped at a stage boundary; verified work is "
        f"preserved. Run `stagemesh diagnose --task {task_id}`, fix the cause, then `stagemesh retry-task` (or raise the limit under "
        "`budgets` in .stagemesh/config.json)."
    )


# --- reports -------------------------------------------------------------------------------------------------------------------


def current_merge_verification(store: Store, task_id: str, since: float, until: float | None) -> dict[str, Any]:
    """Reject mixed ledger epochs, including changes made through this connection."""
    from .workload_preflight import _source_read_epoch

    unknown = {"state": "UNVERIFIABLE", "observation_count": 0, "repository": None, "pr": None}
    try:
        if store.conn.in_transaction:
            return unknown
        epoch = _source_read_epoch(store)
        if epoch is None:
            return unknown
        result = _current_merge_verification(store, task_id, since, until)
        if _source_read_epoch(store) != epoch:
            return {**unknown, "observation_count": result["observation_count"]}
        return result
    except Exception:  # noqa: BLE001 - unreadable or changing authority remains unverifiable
        return unknown


def _recorded_implementation_transport(store: Store, task_id: str, sha: str) -> str | None:
    from .review_identity import implementation_identity

    try:
        identity = implementation_identity(store, task_id, sha)
        return None if identity is None else _receipt_label(identity["provider"])
    except (LookupError, TypeError, ValueError, RecursionError, sqlite3.Error):
        return None


def _current_merge_verification(store: Store, task_id: str, since: float, until: float | None) -> dict[str, Any]:
    """Current local authority, scoped to recorded merge observations; never a hosting refresh."""
    from . import exact_delivery

    result: dict[str, Any] = {"state": "UNVERIFIABLE", "observation_count": 0, "repository": None, "pr": None}
    try:
        rows = store.conn.execute(
            "SELECT payload,created_at FROM audit_events WHERE event_type='delivery.pr_merged_observed' "
            "AND created_at>=? AND (? IS NULL OR created_at<=?) ORDER BY created_at,rowid", (since, until, until),
        )
        observations = []
        damaged = False
        for row in rows:
            try:
                payload = json.loads(row["payload"], object_pairs_hook=exact_delivery._unique_object)
            except (TypeError, ValueError):
                damaged = True
                continue
            if not isinstance(payload, dict) or not isinstance(payload.get("task_id"), str):
                damaged = True
            elif payload["task_id"] == task_id:
                observations.append((payload, row["created_at"]))
        result["observation_count"] = len(observations)
        candidate = store.latest_candidate(task_id)
        root = exact_delivery.project_root(store)
        if damaged or root is None or not root.is_dir() or candidate is None:
            return result
        if not observations:
            result["state"] = "NO_MERGE_OBSERVATION_IN_WINDOW"
            return result
        sha = str(candidate["sha"])
        if len(observations) != 1:
            return result
        observation, recorded_at = observations[0]
        if observation.get("candidate_sha") != sha or _finite_timestamp(recorded_at) is None:
            return result
        if not exact_delivery.verified_merge(store, task_id, sha, record_refusal=False):
            return result
        result.update(
            state="CURRENTLY_VERIFIED_MERGED", repository=observation["repository"],
            pr=observation["pr"], recorded_at=recorded_at, recorded_implementation_transport=None,
        )
        result["recorded_implementation_transport"] = _recorded_implementation_transport(store, task_id, sha)
    except Exception:  # noqa: BLE001 - unavailable local authority is not an accepted delivery or a report failure
        return result
    return result


def _merge_transport_counts(verified: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: dict[str | None, int] = {}
    for receipt in verified:
        transport = receipt["recorded_implementation_transport"]
        counts[transport] = counts.get(transport, 0) + 1
    return [
        {"transport": transport, "verified_task_count": counts[transport]}
        for transport in sorted(counts, key=lambda label: (label is None, label or ""))
    ]


def _retry_groups(rows: list[tuple[str, str, int, int]]) -> dict[str, Any]:
    groups: dict[tuple[str, str], list[int]] = {}
    for kind, state, requests, bound_executions in rows:
        counts = groups.setdefault((kind, state), [0, 0])
        counts[0] += requests
        counts[1] += bound_executions
    return {
        "request_count": sum(counts[0] for counts in groups.values()),
        "execution_bound_count": sum(counts[1] for counts in groups.values()),
        "window_basis": "retry_request_recorded_at",
        "state_basis": "current_retry_ledger",
        "groups": [
            {"kind": kind, "state": state, "request_count": counts[0], "execution_bound_count": counts[1]}
            for (kind, state), counts in sorted(groups.items())
        ],
    }


def _retry_request_state(row: sqlite3.Row, kind: str, task_id: str) -> tuple[str, int]:
    if row["retry_event_id"] is None:
        return "NO_TYPED_ROW", 0
    state = row["state"]
    if row["kind"] != kind or row["task_id"] != task_id or row["request_at"] != row["retry_at"] or state not in RETRY_STATES:
        return "UNVERIFIABLE", 0
    if row["claim_id"] is not None and (row["linked_claim"] is None or state == "QUEUED"):
        return "UNVERIFIABLE", 0
    if state in ("RUNNING", "SUCCEEDED", "FAILED", "UNKNOWN"):
        if row["linked_execution"] is not None and row["execution_status"] == state:
            return state, 1
        return "UNVERIFIABLE", 0
    if row["execution_id"] is not None or (state == "CLAIMED" and row["claim_active"] != 1):
        return "UNVERIFIABLE", 0
    return state, 0


def _recorded_retry_requests(store: Store, task_id: str, since: float, until: float | None) -> dict[str, Any]:
    from .exact_delivery import _unique_object

    event_placeholders = ",".join("?" for _ in RETRY_EVENT_KINDS)
    rows = store.conn.execute(
        "SELECT a.event_type,a.payload,a.created_at AS request_at,r.retry_event_id,r.task_id,r.kind,r.state,"
        "r.created_at AS retry_at,r.claim_id,r.execution_id,c.id AS linked_claim,c.active AS claim_active,"
        "e.id AS linked_execution,e.status AS execution_status "
        "FROM audit_events a LEFT JOIN retry_attempts r ON r.retry_event_id=a.id "
        "LEFT JOIN claims c ON c.id=r.claim_id AND c.task_id=r.task_id "
        "LEFT JOIN executions e ON e.id=r.execution_id AND e.task_id=r.task_id AND e.claim_id=c.id "
        f"WHERE a.event_type IN ({event_placeholders}) AND a.created_at>=? AND (? IS NULL OR a.created_at<=?) "
        "AND json_extract(CASE WHEN json_valid(a.payload) THEN a.payload ELSE '{}' END, '$.task_id')=?",
        (*RETRY_EVENT_KINDS, since, until, until, task_id),
    )
    requests = []
    for row in rows:
        if _finite_timestamp(row["request_at"]) is None:
            continue
        try:
            payload = json.loads(row["payload"], object_pairs_hook=_unique_object)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("task_id") != task_id:
            continue
        kind = RETRY_EVENT_KINDS[row["event_type"]]
        state, linked = _retry_request_state(row, kind, task_id)
        requests.append((kind, state, 1, linked))
    return _retry_groups(requests)


def _review_pair_totals(passed: int, findings: int) -> dict[str, Any]:
    return {
        "completed_pair_count": passed + findings,
        "passed_pair_count": passed,
        "findings_pair_count": findings,
        "window_basis": "first_complete_pair_recorded_at",
        "scope": "first_recorded_normal_adverse_pair_per_task_candidate_baseline_contract_and_policy",
    }


def _review_pair_scope(
    store: Store, task_id: str, candidate: object, payload: dict[str, Any],
) -> tuple[str, str, str, str] | None:
    from .contracts import ContractError, bound_contract_from_record
    from .review import independent_review_verified

    if (
        not independent_review_verified(payload) or payload.get("review_infrastructure_failure")
        or payload.get("role_evidence_errors") or candidate != payload.get("candidate_sha")
    ):
        return None
    baseline, contract, policy = (payload.get(key) for key in ("baseline_sha", "contract_hash", "adverse_policy_digest"))
    commit_pattern = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
    if not all(isinstance(value, str) and re.fullmatch(commit_pattern, value) for value in (candidate, baseline)):
        return None
    if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in (contract, policy)):
        return None
    record = store.contract_binding(task_id, candidate)
    if record is None:
        return None
    try:
        binding = bound_contract_from_record(dict(record)).evidence_payload()
    except (ContractError, TypeError, ValueError):
        return None
    if any(payload.get(key) != value for key, value in binding.items()):
        return None
    return candidate, baseline, contract, policy


def _recorded_role_matches(
    store: Store, task_id: str, scope: tuple[str, str, str, str], role: str, item: object, expected_status: str,
) -> bool:
    if not isinstance(item, dict) or item.get("role") != role or item.get("executed") is not True:
        return False
    candidate, _baseline, contract, policy = scope
    if (item.get("candidate_sha"), item.get("contract_hash"), item.get("policy_digest")) != (candidate, contract, policy):
        return False
    digest, aliases, execution_id = (item.get(key) for key in ("command_digest", "alias_digests", "execution_id"))
    if (
        not isinstance(digest, str) or item.get("command") != f"sha256:{digest}"
        or not isinstance(aliases, list) or digest not in aliases
        or not all(isinstance(alias, str) and re.fullmatch(r"[0-9a-f]{64}", alias) for alias in aliases)
        or not isinstance(execution_id, str) or not execution_id
    ):
        return False
    row = store.conn.execute(
        "SELECT task_id,candidate_sha,kind,status,actor,result FROM executions WHERE id=?", (execution_id,),
    ).fetchone()
    return bool(
        row is not None and
        (row["task_id"], row["candidate_sha"], row["kind"], row["status"], row["actor"]) ==
        (task_id, candidate, "REVIEW", expected_status, item.get("provider")) and
        (expected_status != "FAILED" or row["result"] == "findings")
    )


def _recorded_adverse_completion(
    payload: dict[str, Any],
    adverse: dict[str, Any],
    normal: dict[str, Any],
    outcome: str,
    *,
    allow_same_provider_model_independence: bool = False,
    model_aliases: dict[str, dict[str, str]] | None = None,
    authorized_models: dict[str, tuple[str, ...]] | None = None,
) -> bool:
    from .provider_models import models_are_distinct
    from .review import LEGACY_FAIL, VERDICT_FAIL_WITH_FINDINGS, VERDICT_PASS, _complete_findings, _same_provider

    verdict = adverse.get("verdict")
    if adverse.get("provider") != payload.get("review_provider") or verdict != payload.get("review_verdict"):
        return False
    if verdict == VERDICT_PASS:
        if outcome != "PASSED" or adverse.get("findings") != []:
            return False
    elif verdict not in (VERDICT_FAIL_WITH_FINDINGS, LEGACY_FAIL) or not _complete_findings(adverse.get("findings")):
        return False
    same_provider = _same_provider(adverse["provider"], normal["provider"])
    if same_provider:
        if not allow_same_provider_model_independence or payload.get("independence_basis") != "same_provider_distinct_verified_model":
            return False
        prov = str(adverse["provider"])
        prov_key = prov.casefold()
        aliases = (model_aliases.get(prov) or model_aliases.get(prov_key)) if model_aliases else None
        allowed = (authorized_models.get(prov) or authorized_models.get(prov_key) or ()) if authorized_models else ()
        if not allowed:
            return False
        distinct, _ = models_are_distinct(
            normal.get("requested_model") if isinstance(normal.get("requested_model"), str) else None,
            normal.get("verified_effective_model") if isinstance(normal.get("verified_effective_model"), str) else None,
            adverse.get("requested_model") if isinstance(adverse.get("requested_model"), str) else None,
            adverse.get("verified_effective_model") if isinstance(adverse.get("verified_effective_model"), str) else None,
            aliases=aliases,
            require_verified_effective=True,
            authorized_models=allowed,
        )
        if not distinct:
            return False
    return (
        adverse["execution_id"] != normal["execution_id"]
        and not set(adverse["alias_digests"]).intersection(normal["alias_digests"])
    )


def _recorded_review_implementation(
    store: Store, task_id: str, candidate: str, implementation: tuple[Any, ...],
    normal: dict[str, Any], adverse: dict[str, Any],
) -> bool:
    from .review_identity import implementation_identity

    actor, command, execution_id, origin = implementation
    identity = implementation_identity(store, task_id, candidate)
    return bool(
        identity is not None and actor == identity["provider"] and command == f"sha256:{identity['command_digest']}"
        and {"execution_id": execution_id, "candidate_sha": origin} in identity["origins"]
        and set(identity["alias_digests"]).isdisjoint(set(normal["alias_digests"]).union(adverse["alias_digests"]))
    )


def _recorded_review_pairs(store: Store, task_id: str, since: float, until: float | None) -> dict[str, Any]:
    from .config import ConfigValidationError, load_config
    from .exact_delivery import _unique_object, project_root
    from .review import ROLE_ADVERSE, ROLE_NORMAL, VERDICT_PASS

    allow_same_provider_models = False
    model_aliases: dict[str, dict[str, str]] | None = None
    authorized_models: dict[str, tuple[str, ...]] | None = None
    root = project_root(store, None)
    if root is not None:
        try:
            cfg = load_config(root, detect_remote=False)
            allow_same_provider_models = cfg.allow_same_provider_model_independence
            if allow_same_provider_models:
                model_aliases = {name: spec.alias_map() for name, spec in cfg.provider_specs.items()}
                authorized_models = {
                    name: tuple(dict.fromkeys([*spec.models, *(m for _, ms in spec.role_models for m in ms)]))
                    for name, spec in cfg.provider_specs.items()
                }
        except (ConfigValidationError, OSError, ValueError):
            allow_same_provider_models = False

    normal_records = {}
    completed = {}
    observed_completions = set()
    rows = store.conn.execute(
        "SELECT candidate_sha,status,payload,created_at FROM evidence "
        "WHERE task_id=? AND kind='REVIEW' AND status IN ('PASSED','FAILED') ORDER BY rowid", (task_id,),
    )
    for row in rows:
        try:
            payload = json.loads(row["payload"], object_pairs_hook=_unique_object)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        scope = _review_pair_scope(store, task_id, row["candidate_sha"], payload)
        roles = payload.get("review_roles")
        if scope is None or scope in completed or not isinstance(roles, dict):
            continue
        role = payload.get("review_role")
        implementation = (payload.get("implementer_provider"), payload.get("implementer_command"),
                          payload.get("implementer_execution_id"), payload.get("implementer_origin_candidate"))
        if role == ROLE_NORMAL and set(roles) == {ROLE_NORMAL} and row["status"] == "PASSED":
            normal = roles[ROLE_NORMAL]
            if (_recorded_role_matches(store, task_id, scope, ROLE_NORMAL, normal, "SUCCEEDED")
                and normal["provider"] == payload.get("review_provider") and normal.get("verdict") == VERDICT_PASS
                and payload.get("review_verdict") == VERDICT_PASS and normal.get("findings") == []
                and normal["execution_id"] not in observed_completions):
                normal_records.setdefault(normal["execution_id"], (scope, normal, implementation))
        elif role == ROLE_ADVERSE and set(roles) == {ROLE_NORMAL, ROLE_ADVERSE}:
            normal, adverse = roles[ROLE_NORMAL], roles[ROLE_ADVERSE]
            proof_id = normal.get("execution_id") if isinstance(normal, dict) else None
            expected_execution = "SUCCEEDED" if row["status"] == "PASSED" else "FAILED"
            if (isinstance(proof_id, str) and normal_records.get(proof_id) == (scope, normal, implementation)
                and _recorded_role_matches(store, task_id, scope, ROLE_ADVERSE, adverse, expected_execution)
                and _recorded_adverse_completion(
                    payload, adverse, normal, row["status"],
                    allow_same_provider_model_independence=allow_same_provider_models,
                    model_aliases=model_aliases,
                    authorized_models=authorized_models,
                )
                and _recorded_review_implementation(store, task_id, scope[0], implementation, normal, adverse)):
                completion = adverse["execution_id"]
                if completion in observed_completions or completion in normal_records:
                    continue
                observed_completions.add(completion)
                timestamp = _finite_timestamp(row["created_at"])
                if timestamp is not None:
                    completed[scope] = (timestamp, row["status"])
    outcomes = [outcome for at, outcome in completed.values() if since <= at and (until is None or at <= until)]
    return _review_pair_totals(outcomes.count("PASSED"), outcomes.count("FAILED"))


def _wait_receipt_duration(
    start: sqlite3.Row, stage: str, finishes: list[tuple[sqlite3.Row, dict[str, Any]]], until: float | None,
) -> float | None:
    if len(finishes) != 1:
        return None
    end, payload = finishes[0]
    ended_at = _finite_timestamp(end["created_at"])
    if (
        payload.get("stage") != stage or end["rowid"] <= start["rowid"] or ended_at is None
        or ended_at < start["created_at"] or (until is not None and ended_at > until)
    ):
        return None
    return _valid_duration(payload.get("duration_seconds"))


def _task_provider_waits(store: Store, task_id: str, since: float, until: float | None) -> list[tuple[str, float | None]]:
    from .exact_delivery import _unique_object

    starts = []
    finishes: dict[str, list[tuple[sqlite3.Row, dict[str, Any]]]] = {}
    rows = store.conn.execute(
        "SELECT rowid,id,event_type,payload,created_at FROM audit_events "
        "WHERE event_type IN ('queue.provider_wait','queue.provider_wait_finished') "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=?",
        (task_id,),
    )
    for row in rows:
        try:
            payload = json.loads(row["payload"], object_pairs_hook=_unique_object)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("task_id") != task_id:
            continue
        if row["event_type"] == "queue.provider_wait":
            start = _finite_timestamp(row["created_at"])
            if (payload.get("stage") in ("IMPLEMENT", "REVIEW") and start is not None
                and _finite_timestamp(payload.get("retry_at")) is not None
                and since <= start and (until is None or start <= until)):
                starts.append((row, payload["stage"]))
        elif isinstance(wait_id := payload.get("wait_event_id"), str):
            finishes.setdefault(wait_id, []).append((row, payload))
    return [(stage, _wait_receipt_duration(row, stage, finishes.get(row["id"], []), until)) for row, stage in starts]


def _provider_wait_summary(durations: list[float | None]) -> dict[str, Any]:
    return {
        **invocation_elapsed([{"duration_seconds": duration} for duration in durations]),
        "selected_count": len(durations),
        "source": "recorded_monotonic_provider_wait",
        "window_basis": "provider_wait_started_at",
        "note": "Measured waits end when the same queue process returns the task to retry selection. "
                "Waits can overlap. Unpaired or unusable receipts have unknown duration.",
    }


def _provider_wait_elapsed(measured: list[tuple[str, float | None]]) -> dict[str, Any]:
    return {
        **_provider_wait_summary([duration for _, duration in measured]),
        "by_stage": [
            {"stage": stage, **_provider_wait_summary([duration for kind, duration in measured if kind == stage])}
            for stage in sorted({kind for kind, _ in measured})
        ],
    }


def task_efficiency(store: Store, task_id: str, since: float = 0.0, until: float | None = None) -> dict[str, Any]:
    return _task_efficiency(store, task_id, since, until, _task_provider_waits(store, task_id, since, until))


def _blocked_time_totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    measured = [row["observed_minutes"] for row in rows if row["observed_minutes"] is not None]
    return {
        "observed_minutes": math.fsum(measured) if measured else None,
        "completed_interval_count": sum(row["completed_interval_count"] for row in rows),
        "open_interval_count": sum(row["open_interval_count"] for row in rows),
        "unavailable_task_count": sum(row["unavailable_task_count"] for row in rows),
        "window_basis": "completed_blocked_interval_overlap",
    }


def _recorded_blocked_time(
    store: Store, task_id: str, status: str | None, since: float, until: float | None,
) -> dict[str, Any]:
    intervals = None if status is None else task_blocked_intervals(store, task_id, status)
    if until is not None and until <= since:
        intervals = None if intervals is None else ()
    completed = []
    open_count = 0
    for start, end in intervals or ():
        start_at = start.timestamp()
        if until is not None and start_at >= until:
            continue
        if end is None:
            open_count += 1
            continue
        end_at = end.timestamp()
        clipped_end = end_at if until is None else min(end_at, until)
        if start_at == end_at and since <= start_at:
            completed.append(0.0)
        elif clipped_end > max(start_at, since):
            completed.append((clipped_end - max(start_at, since)) / 60)
    return {
        "observed_minutes": math.fsum(completed) if completed else None,
        "completed_interval_count": len(completed),
        "open_interval_count": open_count,
        "unavailable_task_count": int(intervals is None),
        "window_basis": "completed_blocked_interval_overlap",
    }


def _task_efficiency(
    store: Store, task_id: str, since: float, until: float | None, wait_samples: list[tuple[str, float | None]],
) -> dict[str, Any]:
    calls = provider_calls(store, task_id, since, until)
    by_purpose: dict[str, int] = {}
    for call in calls:
        by_purpose[str(call.get("purpose"))] = by_purpose.get(str(call.get("purpose")), 0) + 1
    streak, signature = equivalent_failure_streak(calls)
    failures: dict[str, int] = {}
    for call in calls:
        if call.get("outcome") != "succeeded":
            key = str(call.get("failure_class") or call.get("outcome"))
            failures[key] = failures.get(key, 0) + 1
    transitions = [
        _loads(r["payload"]) for r in store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type=? AND json_extract(payload, '$.task_id') = ? AND created_at>=? "
            "AND (? IS NULL OR created_at<=?) ORDER BY created_at, rowid", (STAGE_TRANSITION, task_id, since, until, until),
        )
    ]
    ran = reused = 0
    elapsed = execution_elapsed(store, [task_id], since, until)
    for row in store.conn.execute(
        "SELECT payload FROM evidence WHERE task_id=? AND kind='VALIDATION' AND created_at>=? "
        "AND (? IS NULL OR created_at<=?)", (task_id, since, until, until),
    ):
        reuse = _loads(row["payload"]).get("validation_reuse") or {}
        ran += len(reuse.get("ran") or [])
        reused += len(reuse.get("reused") or [])
    task = store.get_task(task_id)
    merged = store.conn.execute(
        "SELECT created_at FROM audit_events WHERE event_type='window.fast_forward_merged' AND json_extract(payload, '$.task_id') = ? "
        "ORDER BY created_at LIMIT 1", (task_id,),
    ).fetchone()
    return {
        "task_id": task_id,
        "current_merge_verification": current_merge_verification(store, task_id, since, until),
        "provider_attempts": len(calls),
        "attempts_by_purpose": by_purpose,
        "purpose_note": PURPOSE_NOTE,
        "usage_by_role": _grouped_usage(calls, "purpose", "role"),
        "usage_by_provider": _grouped_usage(calls, "provider", "provider"),
        "usage_by_model": _grouped_usage(calls, "model", "model"),
        "usage_by_provider_model_role": _provider_model_role_usage(calls),
        "recorded_retry_requests": _recorded_retry_requests(store, task_id, since, until),
        "recorded_review_pairs": _recorded_review_pairs(store, task_id, since, until),
        "recorded_blocked_time": _recorded_blocked_time(store, task_id, None if task is None else str(task["status"]), since, until),
        "provider_wait_elapsed": _provider_wait_elapsed(wait_samples),
        "usage_by_outcome": _grouped_usage(calls, "outcome", "outcome"),
        "invocation_elapsed": invocation_elapsed(calls),
        "equivalent_failure_retries": sum(count - 1 for count in failures.values() if count > 1),
        "current_equivalent_failure_streak": {"count": streak, "class": signature},
        "failure_classes": failures,
        "stage_transitions": len(transitions),
        "checks_executed": ran,
        "checks_reused": reused,
        "validation_seconds": _validation_seconds(elapsed),
        "execution_elapsed": elapsed,
        "usage": usage_totals(calls),
        "created_at": None if task is None else float(task["created_at"]),
        "merged_at": None if merged is None else float(merged["created_at"]),
        "seconds_to_merge": None if (task is None or merged is None) else round(float(merged["created_at"]) - float(task["created_at"]), 3),
    }


class ObservationError(ValueError):
    """A fixed error code safe to show without exposing observation input."""


def _observation_fields(value: object, fields: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != fields:
        raise ObservationError("INVALID_FIELDS")
    return value


def _matching_text(value: object, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ObservationError("INVALID_VALUE")
    return value


def _observation_time(value: object) -> datetime:
    return datetime.fromisoformat(_matching_text(value, _OBSERVATION_TIME))


def _observation_amount(value: object) -> str:
    return _matching_text(value, _OBSERVATION_DECIMAL)


def _period_scope(raw: object, kind: str, observed: datetime) -> tuple[str, str, str]:
    unit_key, unit_pattern = _PERIOD_OBSERVATION_UNITS[kind]
    value = _observation_fields(raw, {"amount", unit_key, "period_start", "period_end"})
    _observation_amount(value["amount"])
    unit = _matching_text(value[unit_key], unit_pattern)
    start, end = (_matching_text(value[key], _OBSERVATION_DAY) for key in ("period_start", "period_end"))
    end_date = date.fromisoformat(end)
    if not 0 < (end_date - date.fromisoformat(start)).days <= 366:
        raise ObservationError("INVALID_PERIOD")
    if kind in _BILLING_STATEMENT_LABELS and end_date > observed.date():
        raise ObservationError("INVALID_PERIOD")
    return unit, start, end


def _quota_scope(raw: object, observed: datetime) -> tuple[str]:
    if isinstance(raw, dict) and "reset_at" in raw:
        value = _observation_fields(raw, {"remaining", "unit", "expires_at", "reset_at"})
        if value["reset_at"] is not None and _observation_time(value["reset_at"]) <= observed:
            raise ObservationError("INVALID_RESET")
    else:
        value = _observation_fields(raw, {"remaining", "unit", "expires_at"})
    expires = _observation_time(value["expires_at"])
    if not timedelta(0) < expires - observed <= timedelta(days=7):
        raise ObservationError("INVALID_EXPIRY")
    remaining = _observation_amount(value["remaining"])
    unit = value["unit"]
    if unit not in ("requests", "tokens", "credits", "percent"):
        raise ObservationError("INVALID_UNIT")
    if unit in ("requests", "tokens", "credits") and "." in remaining:
        raise ObservationError("INVALID_VALUE")
    if unit == "percent" and Decimal(remaining) > 100:
        raise ObservationError("INVALID_VALUE")
    return (unit,)


def _observation_scope(record: object) -> tuple[str, ...]:
    row = _observation_fields(record, {
        "version", "kind", "provider", "entry_id", "observed_at", "citation_digest", "supersedes", "value",
    })
    if type(row["version"]) is not int or row["version"] != 1:
        raise ObservationError("INVALID_VERSION")
    _matching_text(row["entry_id"], _ENTRY_ID)
    _matching_text(row["citation_digest"], _CITATION)
    if row["supersedes"] is not None:
        _matching_text(row["supersedes"], _ENTRY_ID)
    provider = row["provider"]
    if not isinstance(provider, str) or not provider or not provider.isprintable() or any(char.isspace() for char in provider):
        raise ObservationError("INVALID_VALUE")
    observed = _observation_time(row["observed_at"])
    kind = row["kind"]
    if isinstance(kind, str) and kind in _PERIOD_OBSERVATION_UNITS:
        scope = _period_scope(row["value"], kind, observed)
    elif kind == "quota_snapshot":
        scope = _quota_scope(row["value"], observed)
    else:
        raise ObservationError("INVALID_KIND")
    if redact_mapping(row) != row:
        raise ObservationError("REDACTION_REQUIRED")
    return (kind, provider, *scope)


def _unique_observation_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ObservationError("DUPLICATE_FIELD")
    return result


def _decode_observation(raw: bytes | str) -> Any:
    try:
        return json.loads(raw, object_pairs_hook=_unique_observation_object)
    except ObservationError:
        raise
    except (ValueError, RecursionError):
        raise ObservationError("INVALID_JSON") from None


def _advance_observation(
    row: dict[str, Any], heads: dict[tuple[str, ...], dict[str, Any]], entries: dict[str, dict[str, Any]],
) -> bool:
    scope = _observation_scope(row)
    entry_id = row["entry_id"]
    if entry_id in entries:
        if entries[entry_id] != row:
            raise ObservationError("ENTRY_CONFLICT")
        return False
    head = heads.get(scope)
    if row["supersedes"] != (None if head is None else head["entry_id"]):
        raise ObservationError("INVALID_SUPERSESSION")
    if head is not None and _observation_time(row["observed_at"]) < _observation_time(head["observed_at"]):
        raise ObservationError("INVALID_SUPERSESSION")
    if scope[0] in _PERIOD_OBSERVATION_UNITS and head is None:
        start, end = scope[3:]
        if any(key[:3] == scope[:3] and key[3] < end and start < key[4] for key in heads):
            raise ObservationError("OVERLAPPING_PERIOD")
    heads[scope], entries[entry_id] = row, row
    return True


def _observation_digest(previous: str, receipt: dict[str, Any]) -> str:
    encoded = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(bytes.fromhex(previous) + encoded).hexdigest()


def _read_observations(
    store: Store,
) -> tuple[dict[tuple[str, ...], dict[str, Any]], dict[str, dict[str, Any]], str, str | None]:
    rows = store.conn.execute(
        "SELECT id, event_type, CASE WHEN length(CAST(payload AS BLOB)) <= ? THEN payload END "
        "FROM audit_events WHERE event_type IN (?, ?) ORDER BY rowid LIMIT ?",
        (_OBSERVATION_RECEIPT_BYTES, OPERATOR_OBSERVATION, _OBSERVATION_CHECKPOINT, _OBSERVATION_LIMIT + 2),
    ).fetchall()
    if len(rows) > _OBSERVATION_LIMIT + 1:
        raise ObservationError("HISTORY_LIMIT")
    heads: dict[tuple[str, ...], dict[str, Any]] = {}
    entries: dict[str, dict[str, Any]] = {}
    if not rows:
        return heads, entries, "", None
    checkpoint_id, event_type, raw = rows[0]
    if event_type != _OBSERVATION_CHECKPOINT or not isinstance(raw, str):
        raise ObservationError("INVALID_HISTORY")
    mark = _observation_fields(_decode_observation(raw), {"count", "digest"})
    digest = ""
    for _receipt_id, event_type, raw in rows[1:]:
        if event_type != OPERATOR_OBSERVATION or not isinstance(raw, str):
            raise ObservationError("INVALID_HISTORY")
        envelope = _observation_fields(_decode_observation(raw), {"provenance", "observation"})
        if envelope["provenance"] != "OPERATOR_INPUT" or not _advance_observation(envelope["observation"], heads, entries):
            raise ObservationError("INVALID_HISTORY")
        digest = _observation_digest(digest, envelope)
    if type(mark["count"]) is not int or mark["count"] != len(entries) or not entries or mark["digest"] != digest:
        raise ObservationError("INVALID_HISTORY")
    return heads, entries, digest, checkpoint_id


def _write_observation_checkpoint(store: Store, checkpoint_id: str | None, count: int, digest: str) -> None:
    # Keep the head marker outside the append-only observation tail so losing a suffix cannot restore old values.
    payload = {"count": count, "digest": digest}
    if checkpoint_id is None:
        record_audit(store, _OBSERVATION_CHECKPOINT, payload)
    else:
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(payload, sort_keys=True), checkpoint_id))


def import_operator_observation(store: Store, path: Path, providers: set[str]) -> str:
    try:
        with path.open("rb") as handle:
            raw = handle.read(_OBSERVATION_BYTES + 1)
    except (OSError, ValueError):
        raise ObservationError("INPUT_UNREADABLE") from None
    if len(raw) > _OBSERVATION_BYTES:
        raise ObservationError("INPUT_LIMIT")
    try:
        row = _decode_observation(raw.decode("utf-8"))
        _observation_scope(row)
    except ObservationError:
        raise
    except ValueError:
        raise ObservationError("INVALID_VALUE") from None
    if row["provider"] not in providers:
        raise ObservationError("UNKNOWN_PROVIDER")
    return _store_observation(store, row)


def _store_observation(store: Store, row: dict[str, Any]) -> str:
    try:
        with store.conn.atomic():
            heads, entries, digest, checkpoint_id = _read_observations(store)
            if not _advance_observation(row, heads, entries):
                return "ALREADY_IMPORTED"
            if len(entries) > _OBSERVATION_LIMIT:
                raise ObservationError("HISTORY_LIMIT")
            receipt = {"provenance": "OPERATOR_INPUT", "observation": row}
            if len(json.dumps(receipt, sort_keys=True).encode()) > _OBSERVATION_RECEIPT_BYTES:
                raise ObservationError("INPUT_LIMIT")
            _write_observation_checkpoint(store, checkpoint_id, len(entries), _observation_digest(digest, receipt))
            record_audit(store, OPERATOR_OBSERVATION, receipt)
        return "IMPORTED"
    except ObservationError:
        raise
    except (sqlite3.Error, ValueError):
        raise ObservationError("HISTORY_UNAVAILABLE") from None


def _operator_observation_report(store: Store, providers: set[str], now: datetime) -> dict[str, Any]:
    try:
        heads, _entries, _digest, _checkpoint = _read_observations(store)
    except (ValueError, sqlite3.Error):
        return {"state": "UNKNOWN", "entries": []}
    entries = []
    for scope, row in sorted(heads.items()):
        expired = scope[0] == "quota_snapshot" and _observation_time(row["value"]["expires_at"]) <= now
        available = row["provider"] in providers and _observation_time(row["observed_at"]) <= now and not expired
        observation = {**row, "provenance": "OPERATOR_INPUT"} if available else None
        if observation is not None and scope[0] in _BILLING_STATEMENT_LABELS:
            # The import records the operator's cited source without authenticating it.
            observation["source"] = {"provenance": "BILLING_STATEMENT", "authenticated": False}
        entries.append({
            "kind": scope[0], "provider": row["provider"], "scope": list(scope[2:]),
            "state": "RECORDED" if available else "UNKNOWN",
            "observation": observation,
        })
    return {"state": "RECORDED" if any(item["state"] == "RECORDED" for item in entries) else "UNKNOWN", "entries": entries}


def _objective_authority_paths(root: Path) -> list[Path]:
    from .objective_governance import ARTIFACT_ROOT

    roots = [root / ARTIFACT_ROOT, root / ".stagemesh/objective-delivery"]
    paths = list(roots)
    for parent in roots:
        if not parent.resolve().is_relative_to(root):
            raise ValueError("objective authority outside the project")
        if not parent.exists():
            continue
        for directory in sorted(parent.iterdir()):
            paths.append(directory)
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("invalid objective authority directory")
            for child in sorted(directory.iterdir()):
                paths.append(child)
                if child.is_dir() and not child.is_symlink():
                    paths.extend(sorted(child.iterdir()))
    return paths


def _allocation_authority_epoch(store: Store, ids: list[str]) -> tuple[Any, ...] | None:
    from .contracts import task_contract_path
    from .exact_delivery import project_root
    from .git import GitError, GitWorkspace
    from .github import _repository_config_digest
    from .profile import PROFILE_FILE
    from .spec_planning import planning_artifact_paths, planning_challenge_path
    from .workload_preflight import DEFAULT_SNAPSHOT

    root = project_root(store)
    if root is None:
        return None
    try:
        git = GitWorkspace(root)
        head = git.head()
        refs = git.run("for-each-ref", "--format=%(refname):%(objectname)", "refs/heads").stdout
        repository_config = _repository_config_digest(root)
        if repository_config is None:
            return None
        paths = [root / DEFAULT_SNAPSHOT, root / ".stagemesh/config.json", root / PROFILE_FILE, *_objective_authority_paths(root)]
        for task in ids:
            contract = task_contract_path(root, task)
            if contract is not None:
                paths.append(contract)
            paths.extend((*planning_artifact_paths(root, task), planning_challenge_path(root, task)))
        fingerprints = []
        for path in paths:
            if not path.resolve().is_relative_to(root):
                return None
            try:
                stat = path.stat()
            except FileNotFoundError:
                fingerprints.append((path, None))
            else:
                fingerprints.append((path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        return root, head, refs, repository_config, tuple(fingerprints)
    except (GitError, OSError, RuntimeError, ValueError):
        return None


def _subscription_allocations(
    observations: dict[str, Any], verified: list[dict[str, Any]],
    now: datetime, since: float, until: float | None, configured: set[str],
) -> list[dict[str, Any]]:
    entries = []
    for item in observations["entries"]:
        row = item["observation"]
        if item["kind"] != "subscription_spend" or row is None or row["provider"] not in configured:
            continue
        value = row["value"]
        start, end = (
            datetime.fromisoformat(value[field]).replace(tzinfo=UTC)
            for field in ("period_start", "period_end")
        )
        start_at, end_at = start.timestamp(), end.timestamp()
        if end > now or not since <= start_at or (until is not None and not until >= end_at):
            continue
        divisor = sum(start_at <= merge["recorded_at"] < end_at for merge in verified)
        if divisor:
            entries.append({
                "entry_id": row["entry_id"], "provider": row["provider"],
                "currency": value["currency"], "period_start": value["period_start"], "period_end": value["period_end"],
                "amount_numerator": value["amount"], "verified_task_divisor": divisor,
            })
    return entries


def efficiency_report(
    store: Store, task_ids: list[str] | None = None, since: float = 0.0, until: float | None = None,
    *, observation_providers: set[str] | None = None, allocate_subscriptions: bool = False,
) -> dict[str, Any]:
    from .workload_preflight import _source_read_epoch

    now = datetime.now(UTC)
    epoch = _source_read_epoch(store) if allocate_subscriptions and task_ids is None and not store.conn.in_transaction else None
    ids = list(dict.fromkeys(task_ids)) if task_ids is not None else [str(r["id"]) for r in store.tasks()]
    authority = _allocation_authority_epoch(store, ids) if epoch is not None else None
    wait_samples = {task: _task_provider_waits(store, task, since, until) for task in ids}
    all_tasks = [_task_efficiency(store, task, since, until, wait_samples[task]) for task in ids]
    tasks = [t for t in all_tasks if t["provider_attempts"] or t["stage_transitions"] or t["checks_executed"] or t["checks_reused"]
             or t["current_merge_verification"]["observation_count"] or t["execution_elapsed"]["selected_count"]
             or t["execution_elapsed"]["unassignable_start_count"] or t["recorded_retry_requests"]["request_count"]
             or t["recorded_review_pairs"]["completed_pair_count"] or t["provider_wait_elapsed"]["selected_count"]
             or t["recorded_blocked_time"]["completed_interval_count"] or t["recorded_blocked_time"]["open_interval_count"]
             or (task_ids is not None and t["recorded_blocked_time"]["unavailable_task_count"])]
    elapsed = execution_elapsed(store, ids, since, until)
    delivery = [task["current_merge_verification"] for task in all_tasks]
    verified = [item for item in delivery if item["state"] == "CURRENTLY_VERIFIED_MERGED"]
    calls = [call for t in ids for call in provider_calls(store, t, since, until)]
    objectives = []
    for objective_id, objective_task_ids in _objective_tasks(store).items():
        selected = objective_task_ids.intersection(ids)
        objective_calls = [call for task_id in sorted(selected) for call in provider_calls(store, task_id, since, until)]
        if objective_calls:
            objectives.append({
                "objective_id": objective_id,
                "task_ids": sorted(selected),
                "provider_attempts": len(objective_calls),
                "usage": usage_totals(objective_calls),
            })
    observations = (
        _operator_observation_report(store, observation_providers, now)
        if task_ids is None and observation_providers is not None else None
    )
    allocation = []
    if authority is not None and observations is not None:
        from .config import load_config

        try:
            configured = set(load_config(authority[0]).provider_commands)
        except (OSError, ValueError):
            configured = set()
        if _allocation_authority_epoch(store, ids) == authority and _source_read_epoch(store) == epoch:
            allocation = _subscription_allocations(observations, verified, now, since, until, configured)
    return {
        "tasks": tasks,
        "current_merge_verification": {
            "verified_task_count": len(verified),
            "unique_pr_count": len({(item["repository"], item["pr"]) for item in verified}),
            "by_recorded_implementation_transport": _merge_transport_counts(verified),
            "unverifiable_task_count": sum(item["state"] == "UNVERIFIABLE" for item in delivery),
            "no_observation_task_count": sum(item["state"] == "NO_MERGE_OBSERVATION_IN_WINDOW" for item in delivery),
            "selected_task_count": len(ids), "window_basis": "merge_receipt_recorded_at",
            "verified_task_share": {"numerator": len(verified), "denominator": len(ids)} if ids else None,
            "note": "current local authority verification, not historical acceptance or a live hosting recheck; unverified tasks are not counted as accepted",
        },
        "by_objective": objectives,
        "by_provider": _grouped_usage(calls, "provider", "provider"),
        "by_role": _grouped_usage(calls, "purpose", "role"),
        "by_model": _grouped_usage(calls, "model", "model"),
        "by_provider_model_role": _provider_model_role_usage(calls),
        "by_outcome": _grouped_usage(calls, "outcome", "outcome"),
        "window": {"since": since, "until": until},
        "project_scope": "current_store",
        "purpose_note": PURPOSE_NOTE,
        **({"operator_observations": observations} if observations is not None else {}),
        **({"subscription_allocation": {
            "state": "CALCULATED_ESTIMATE" if allocation else "UNKNOWN",
            "entries": allocation,
            "note": "Analytical estimate assigning 100% of each entered subscription amount to this project. "
                    "The divisor is project tasks with a currently verified merge receipt recorded in the period. "
                    "Actual billing, marginal cost, credit use and provider contribution are unknown.",
        }} if allocate_subscriptions else {}),
        "totals": {
            "provider_attempts": sum(t["provider_attempts"] for t in tasks),
            "equivalent_failure_retries": sum(t["equivalent_failure_retries"] for t in tasks),
            "recorded_retry_requests": _retry_groups([
                (row["kind"], row["state"], row["request_count"], row["execution_bound_count"])
                for task in all_tasks for row in task["recorded_retry_requests"]["groups"]
            ]),
            "recorded_review_pairs": _review_pair_totals(
                sum(t["recorded_review_pairs"]["passed_pair_count"] for t in all_tasks),
                sum(t["recorded_review_pairs"]["findings_pair_count"] for t in all_tasks),
            ),
            "recorded_blocked_time": _blocked_time_totals([t["recorded_blocked_time"] for t in all_tasks]),
            "provider_wait_elapsed": _provider_wait_elapsed([sample for samples in wait_samples.values() for sample in samples]),
            "stage_transitions": sum(t["stage_transitions"] for t in tasks),
            "checks_executed": sum(t["checks_executed"] for t in tasks),
            "checks_reused": sum(t["checks_reused"] for t in tasks),
            "validation_seconds": _validation_seconds(elapsed),
            "execution_elapsed": elapsed,
            "usage": usage_totals(calls),
            "invocation_elapsed": invocation_elapsed(calls),
        },
        "note": (
            "token, request and cost totals count only fields reported by providers; unknown fields are never counted as zero; "
            "currencies remain separate; objective groups may overlap and must not be summed; "
            "model publisher and billing account are not inferred from model or transport names; "
            "invocation outcomes do not establish accepted delivery or retry attribution"
        ),
    }


def _format_elapsed(summary: dict[str, Any], label: str = "observed invocation sum") -> str:
    def seconds(key: str) -> str:
        value = summary[key]
        return "unknown" if value is None else f"{value:.3f}s"

    return (f"{label} {seconds('sum_seconds')} (not wall time); "
            f"{summary['sample_count']} duration sample(s), {summary['missing_count']} missing; "
            f"p50 {seconds('p50_seconds')} (min 2), p95 {seconds('p95_seconds')} (nearest rank, min 20)")


def _format_observations(summary: dict[str, Any]) -> list[str]:
    lines = [f"operator observations (OPERATOR_INPUT): {summary['state']}"]
    for item in summary["entries"]:
        row = item["observation"]
        kind = item["kind"]
        if row is None:
            detail = "UNKNOWN"
        elif kind in _PERIOD_OBSERVATION_UNITS:
            value = row["value"]
            unit_key, _pattern = _PERIOD_OBSERVATION_UNITS[kind]
            detail = f"{value['amount']} {value[unit_key]} [{value['period_start']}, {value['period_end']})"
        else:
            value = row["value"]
            detail = f"{value['remaining']} {value['unit']} remaining, expires {value['expires_at']}"
        if kind in _BILLING_STATEMENT_LABELS:
            lines.append(f"  {item['provider']} {_BILLING_STATEMENT_LABELS[kind]} {detail} (BILLING_STATEMENT, unauthenticated)")
        else:
            lines.append(f"  {item['provider']} {kind} {' '.join(item['scope'])}: {detail}")
    return lines


def _format_execution_elapsed(elapsed: dict[str, Any]) -> list[str]:
    lines = ["recorded execution lifecycle elapsed: execution-start cohort; " + elapsed["note"] +
             f"; {elapsed['selected_count']} selected, {elapsed['sample_count']} sample(s), {elapsed['missing_count']} missing; "
             f"{elapsed['unassignable_start_count']} start(s) unassignable to window"]
    for group in elapsed["by_kind"]:
        detail = _format_elapsed(group, "observed lifecycle sum")
        lines.append(f"  stage {group['kind']}: " + detail + f"; missing reasons {group['missing_reasons']}")
    return lines


def _format_blocked_time(blocked: dict[str, Any]) -> str:
    minutes = blocked["observed_minutes"]
    amount = "unknown" if minutes is None else f"{minutes:.3g} min"
    return (f"recorded blocked time {amount} ({blocked['completed_interval_count']} completed in window, "
            f"{blocked['open_interval_count']} still open, {blocked['unavailable_task_count']} task histories unavailable)")


def _format_efficiency_evidence(report: dict[str, Any]) -> list[str]:
    totals = report["totals"]
    lines = []
    retry = totals.get("recorded_retry_requests")
    if retry is not None and retry["request_count"]:
        lines.append(
            f"{retry['request_count']} recorded retry request(s), {retry['execution_bound_count']} linked to an execution. "
            "States are current for requests recorded in the selected window. Provider launches and costs are unavailable from this ledger."
        )
    pairs = totals.get("recorded_review_pairs")
    if pairs is not None and pairs["completed_pair_count"]:
        lines.append(
            f"{pairs['completed_pair_count']} recorded complete review pair(s), "
            f"{pairs['passed_pair_count']} passed and {pairs['findings_pair_count']} with blocking findings. "
            "The window uses the first complete normal and adverse pair for each pinned scope."
        )
    wait = totals.get("provider_wait_elapsed")
    if wait is not None and wait["selected_count"]:
        lines.append(_format_elapsed(wait, "observed provider retry wait")
                     + ". Time until the same queue process returned the task to retry selection. Waits can overlap.")
    if "recorded_blocked_time" in totals:
        lines.append(_format_blocked_time(totals["recorded_blocked_time"])
                     + ". Completed intervals are clipped to the selected window and may overlap across tasks.")
    if "current_merge_verification" in report:
        delivery = report["current_merge_verification"]
        lines.append(f"CURRENTLY_VERIFIED_MERGED: {delivery['verified_task_count']} of {delivery['selected_task_count']} selected task(s), "
                     f"{delivery['unique_pr_count']} unique PR(s); "
                     f"{delivery['unverifiable_task_count']} unverifiable, {delivery['no_observation_task_count']} without observation in window; "
                     "current local authority, merge receipt recorded-time window; not historical acceptance or live hosting status")
        for row in delivery.get("by_recorded_implementation_transport", []):
            transport = row["transport"] or "(unavailable)"
            lines.append(f"  recorded implementation transport {transport}. {row['verified_task_count']} verified task(s).")
    if "invocation_elapsed" in totals:
        lines.append(_format_elapsed(totals["invocation_elapsed"]) + "; window: receipt recorded time")
    if "execution_elapsed" in totals:
        lines.extend(_format_execution_elapsed(totals["execution_elapsed"]))
    if "operator_observations" in report:
        lines.extend(_format_observations(report["operator_observations"]))
    if "subscription_allocation" in report:
        allocation = report["subscription_allocation"]
        lines.append(f"subscription allocation: {allocation['state']}. {allocation['note']}")
        for entry in allocation["entries"]:
            lines.append(
                f"  {entry['provider']} [{entry['period_start']}, {entry['period_end']}): "
                f"{entry['amount_numerator']} {entry['currency']} / {entry['verified_task_divisor']} verified task(s)"
            )
    return lines


def format_efficiency(report: dict[str, Any]) -> list[str]:
    totals = report["totals"]
    usage = totals["usage"]
    validation_time = "unknown" if totals["validation_seconds"] is None else f"{totals['validation_seconds']:.1f}s (observed sum)"
    lines = [
        f"provider attempts: {totals['provider_attempts']} (repeated equivalent failure receipts: {totals['equivalent_failure_retries']})",
        PURPOSE_NOTE,
        f"checks executed: {totals['checks_executed']}, reused: {totals['checks_reused']}; validation time {validation_time}; stage transitions: {totals['stage_transitions']}",
        "usage (provider-reported): "
        + (f"input {usage['input']}, output {usage['output']}, cached input {usage['cached_input']}" if usage["calls_reporting"] else "unknown")
        + f"; {usage['calls_reporting']} call(s) reported, {usage['calls_unknown']} unknown",
        "requests (provider-reported): "
        + (str(usage["requests"]) if usage["request_calls_reporting"] else "unknown")
        + f"; {usage['request_calls_reporting']} call(s) reported, {usage['request_calls_unknown']} unknown",
        "cost (provider-reported): "
        + (", ".join(f"{item['amount']} {item['currency']}" for item in usage["costs"]) if usage["costs"] else "unknown")
        + f"; {usage['cost_calls_reporting']} call(s) reported, {usage['cost_calls_unknown']} unknown"
        + ("; mixed currencies not summed" if len(usage["costs"]) > 1 else ""),
    ]
    lines.extend(_format_efficiency_evidence(report))
    for grouping, label in (("by_provider", "provider"), ("by_role", "role"), ("by_model", "model"), ("by_outcome", "outcome")):
        for group in report.get(grouping, []):
            if "invocation_elapsed" in group:
                lines.append(f"  {label} {group[label]}: " + _format_elapsed(group["invocation_elapsed"]))
    for group in report.get("by_model", []):
        lines.append(f"reported model {group['model']}: {group['provider_attempts']} invocation(s)")
    for group in report.get("by_provider_model_role", []):
        usage = group["usage"]
        counts = ", ".join(f"{field.replace('_', ' ')} {usage[field] if usage[field] is not None else 'unknown'}"
                           for field in ("input", "output", "cached_input"))
        lines.append(
            f"  provider transport {group['provider'] or '(unavailable)'}, provider-reported model {group['model'] or '(unavailable)'}, "
            f"recorded role {group['role']}. {group['provider_attempts']} call(s). {counts}. "
            + _format_elapsed(group["invocation_elapsed"])
        )
    for group in report.get("by_outcome", []):
        cost = group["usage"]["costs"]
        amounts = ", ".join(f"{item['amount']} {item['currency']}" for item in cost) if cost else "unknown"
        lines.append(f"invocation outcome {group['outcome']}: {group['provider_attempts']} call(s); provider-reported cost {amounts}")
    for task in report["tasks"]:
        lines.append(
            f"  {task['task_id']}: {task['provider_attempts']} attempt(s) {task['attempts_by_purpose']}, "
            f"{task['equivalent_failure_retries']} repeated equivalent failure receipt(s), {task['checks_executed']} ran/{task['checks_reused']} reused"
            + ("" if task["seconds_to_merge"] is None else f", {task['seconds_to_merge']:.0f}s to merge")
            + ("; " + _format_elapsed(task["invocation_elapsed"]) if "invocation_elapsed" in task else "")
        )
        for group in task.get("execution_elapsed", {}).get("by_kind", []):
            lines.append(f"    stage {group['kind']}: " + _format_elapsed(group, "observed lifecycle sum"))
        blocked = task.get("recorded_blocked_time")
        if blocked is not None and (blocked["completed_interval_count"] or blocked["open_interval_count"] or blocked["unavailable_task_count"]):
            lines.append("    " + _format_blocked_time(blocked))
    return lines


def provider_budget_refusal(store: Store, task_id: str, project: Path) -> str | None:
    """Refuse another provider/recovery call when its durable task or window budget is exhausted."""
    from .config import load_config
    from .window_journal import STARTED, latest_task_context

    policy = BudgetPolicy.from_config(load_config(project).budgets)
    verdict = check_task_budget(store, task_id, policy)
    context = latest_task_context(store, task_id)
    if verdict is None and context is not None:
        started = store.conn.execute(
            "SELECT created_at FROM audit_events WHERE event_type=? AND json_extract(payload, '$.window_id')=? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (STARTED, context.get("window_id")),
        ).fetchone()
        if started is not None:
            verdict = check_window_budget(store, float(started["created_at"]), policy)
    if verdict is None:
        return None
    store.add_audit_event(BUDGET_EXHAUSTED, {
        "task_id": task_id, "budget": verdict.exceeded, "observed": verdict.observed, "limit": verdict.limit,
    })
    return (
        f"budget_exhausted ({verdict.exceeded}): {verdict.detail}; limit {verdict.limit}. "
        "Provider dispatch stopped at a budget boundary; verified work is preserved for supervised recovery."
    )
