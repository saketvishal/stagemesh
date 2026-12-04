"""Efficiency accounting and budgets, through the real adapters, drive loop and window.

Accounting: provider attempts, purposes, failure classes, provider-reported usage (unknown is never zero), stage transitions, checks
run/reused and validation time. Budgets: limits derived from the ledger, so they survive new windows and restarts, and enforced only
between stages.
"""

from __future__ import annotations

import json
import sys
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

import pytest
from test_completion_integrity import TASK, FakeReviewAdapter
from test_completion_integrity import Rig as CompletionRig
from test_distinct_review_roles import role_rig as role_rig
from test_run_window import FRESH, IN_SYNC, OK_PROVIDERS, Clock
from test_survivor_wave import Rig as WaveRig
from test_survivor_wave import make_store

import stagemesh.cli as cli_module
import stagemesh.run_window as rw
from stagemesh import readiness
from stagemesh.config import ConfigValidationError, load_config
from stagemesh.diagnosis import DiagnosisPolicy
from stagemesh.domain import EvidenceKind, EvidenceStatus, TaskStatus
from stagemesh.efficiency import (
    OPERATOR_OBSERVATION,
    PROVIDER_CALL,
    BudgetPolicy,
    Usage,
    check_task_budget,
    efficiency_report,
    equivalent_failure_streak,
    extract_usage,
    failure_class,
    format_efficiency,
    import_operator_observation,
    provider_calls,
    record_provider_call,
    task_efficiency,
    usage_totals,
)
from stagemesh.execution import SubprocessExecutor
from stagemesh.persistence import Store
from stagemesh.providers import RuntimeCommandAdapter
from stagemesh.run_ready import RunSummary, drive_task

PY = sys.executable


@pytest.fixture
def observation_cli(tmp_path: Path, capsys):
    project = tmp_path / "project"
    config = project / ".stagemesh" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"providers": {"fixture": "fixture-command"}}), encoding="utf-8")
    path = tmp_path / "observation.json"

    def run(*args: str) -> tuple[int, dict]:
        code = cli_module.main(["--project", str(project), "efficiency", "--json", *args])
        captured = capsys.readouterr()
        assert not captured.err
        return code, json.loads(captured.out)

    def enter(value: dict | str, *args: str) -> tuple[int, dict]:
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return run("--import-observation", str(path), *args)

    return project, config, run, enter


def _observation(number: int = 1, **overrides) -> dict:
    return {
        "version": 1, "kind": "subscription_spend", "provider": "fixture",
        "entry_id": f"{number:032x}", "observed_at": "2026-01-01T00:00:00Z",
        "citation_digest": "a" * 64, "supersedes": None,
        "value": {"amount": "12.34", "currency": "USD", "period_start": "2026-01-01", "period_end": "2026-02-01"},
        **overrides,
    }


def test_operator_observations_store_exact_decimal_and_describe_only_current_heads(observation_cli) -> None:
    project, _config, report, enter = observation_cli
    original = _observation()
    correction = _observation(2, supersedes=original["entry_id"], value={**original["value"], "amount": "0"})
    assert enter(original) == (0, {"status": "IMPORTED"})
    assert enter(correction) == (0, {"status": "IMPORTED"})
    assert enter(original) == (0, {"status": "ALREADY_IMPORTED"})
    assert enter(_observation(3, supersedes=original["entry_id"]))[1]["code"] == "INVALID_SUPERSESSION"
    assert enter(_observation(2))[1]["code"] == "ENTRY_CONFLICT"

    result = report()[1]
    (item,) = result["operator_observations"]["entries"]
    assert item["observation"] == {**correction, "provenance": "OPERATOR_INPUT"}
    assert result["totals"]["usage"]["costs"] == []
    assert "operator_observations" not in report("--task", "missing")[1]
    reopened = Store(cli_module.db_path(project))
    try:
        assert [r["observation"] for r in _events(reopened, OPERATOR_OBSERVATION)] == [original, correction]
    finally:
        reopened.close()


def test_operator_observations_enforce_periods_and_do_not_fall_back_after_expiry(observation_cli) -> None:
    _project, config, report, enter = observation_cli
    original = _observation()
    assert enter(original)[0] == 0
    overlap = _observation(2, value={**original["value"], "period_start": "2026-01-15", "period_end": "2026-02-15"})
    assert enter(overlap)[1]["code"] == "OVERLAPPING_PERIOD"
    assert enter(_observation(2, value={**original["value"], "period_start": "2026-02-01", "period_end": "2026-03-01"}))[0] == 0

    now = datetime.now(UTC).replace(microsecond=0)
    observed = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    active = _observation(3, kind="quota_snapshot", observed_at=observed, value={
        "remaining": "23.75", "unit": "percent",
        "expires_at": (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
    })
    assert enter(active)[0] == 0
    quota, *_spend = report()[1]["operator_observations"]["entries"]
    assert quota["observation"]["value"]["remaining"] == "23.75"
    expired = _observation(4, kind="quota_snapshot", observed_at=observed, supersedes=active["entry_id"], value={
        **active["value"], "expires_at": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
    })
    assert enter(expired)[0] == 0
    quota, *_spend = report()[1]["operator_observations"]["entries"]
    assert quota["state"] == "UNKNOWN" and quota["observation"] is None
    config.write_text('{"providers": {}}', encoding="utf-8")
    observations = report()[1]["operator_observations"]
    assert observations["state"] == "UNKNOWN"
    assert all(item["observation"] is None for item in observations["entries"])
    assert enter(original)[1]["code"] == "UNKNOWN_PROVIDER"


def test_operator_observations_use_the_exact_registered_provider_name(observation_cli) -> None:
    _project, config, report, enter = observation_cli
    config.write_text(json.dumps({"providers": {"Fixture.A-é": "fixture-command"}}), encoding="utf-8")
    assert enter(_observation(provider="fixture.a-é"))[1]["code"] == "UNKNOWN_PROVIDER"
    assert enter(_observation(provider="Fixture.A-é")) == (0, {"status": "IMPORTED"})
    (item,) = report()[1]["operator_observations"]["entries"]
    assert item["observation"]["provider"] == "Fixture.A-é"


def test_operator_observations_preserve_exact_amount_within_file_bound(observation_cli) -> None:
    _project, _config, report, enter = observation_cli
    original = _observation()
    amount = "8" * 90 + ".009"
    original["value"]["amount"] = amount
    assert enter(original)[0] == 0
    (item,) = report()[1]["operator_observations"]["entries"]
    assert item["observation"]["value"]["amount"] == amount


def _billing_observation(number: int, kind: str, **overrides) -> dict:
    value = {"amount": "34.56789", "period_start": "2026-01-01", "period_end": "2026-02-01"}
    value.update({"currency": "USD"} if kind == "api_billed_amount" else {"unit": "credits"})
    return _observation(
        number, kind=kind, observed_at="2026-02-01T00:00:00Z", value=value, **overrides,
    )


def test_operator_billing_observations_remain_separate_from_reported_costs(observation_cli) -> None:
    project, _config, report, enter = observation_cli
    billed = _billing_observation(2, "api_billed_amount")
    credits = _billing_observation(3, "purchased_credit_usage")
    credits["value"]["amount"] = "0"
    for observation in (_observation(), billed, credits):
        assert enter(observation) == (0, {"status": "IMPORTED"})
    assert enter(credits) == (0, {"status": "ALREADY_IMPORTED"})
    with closing(Store(cli_module.db_path(project))) as store:
        store.upsert_task("synthetic task", source_id="synthetic")
        record_provider_call(
            store, task_id="synthetic", purpose="implementation", provider="fixture", outcome="succeeded",
            duration_seconds=1, usage=Usage(cost_amount="0.05", cost_currency="USD"),
        )

    result = report("--allocate-subscriptions")[1]
    rows = {item["kind"]: item["observation"] for item in result["operator_observations"]["entries"]}
    for statement in (billed, credits):
        assert rows[statement["kind"]] == {
            **statement, "provenance": "OPERATOR_INPUT",
            "source": {"provenance": "BILLING_STATEMENT", "authenticated": False},
        }
    assert rows["subscription_spend"] == {**_observation(), "provenance": "OPERATOR_INPUT"}
    assert result["totals"]["usage"]["costs"] == [{"amount": "0.05", "currency": "USD"}]
    assert result["subscription_allocation"]["entries"] == []
    assert "operator_observations" not in report("--task", "synthetic")[1]
    output = "\n".join(format_efficiency(result))
    assert "API billed amount 34.56789 USD" in output
    assert "purchased credits used 0 credits" in output
    assert "BILLING_STATEMENT, unauthenticated" in output
    assert "cost (provider-reported): 0.05 USD" in output


@pytest.mark.parametrize("kind", ("api_billed_amount", "purchased_credit_usage"))
def test_statement_period_and_supersession_are_validated_per_kind(observation_cli, kind) -> None:
    _project, config, report, enter = observation_cli
    original = _billing_observation(1, kind)
    assert enter(original)[0] == 0
    overlap = _billing_observation(2, kind)
    overlap["value"]["period_start"] = "2026-01-15"
    assert enter(overlap)[1]["code"] == "OVERLAPPING_PERIOD"
    future_period = _billing_observation(3, kind)
    future_period["value"]["period_end"] = "2026-02-02"
    assert enter(future_period)[1]["code"] == "INVALID_PERIOD"
    wrong_kind = "purchased_credit_usage" if kind == "api_billed_amount" else "api_billed_amount"
    assert enter(_billing_observation(4, wrong_kind, supersedes=original["entry_id"]))[1]["code"] == "INVALID_SUPERSESSION"
    correction = _billing_observation(5, kind, supersedes=original["entry_id"])
    correction["value"]["amount"] = "19.25"
    assert enter(correction)[0] == 0
    private = _billing_observation(6, kind)
    private["value"]["account_id"] = "private account identifiers do not belong in receipts"
    assert enter(private) == (1, {"status": "REJECTED", "code": "INVALID_FIELDS"})
    (row,) = report()[1]["operator_observations"]["entries"]
    assert row["observation"]["entry_id"] == correction["entry_id"]
    config.write_text('{"providers": {}}', encoding="utf-8")
    (row,) = report()[1]["operator_observations"]["entries"]
    assert row["state"] == "UNKNOWN" and row["observation"] is None


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (_observation(version=True), "INVALID_VERSION"),
        (_observation(observed_at="2026-02-30T00:00:00Z"), "INVALID_VALUE"),
        (_observation(citation_digest="input that must stay private"), "INVALID_VALUE"),
        (_observation(provider="sk-privatevalue"), "REDACTION_REQUIRED"),
        (_observation(unexpected="input that must stay private"), "INVALID_FIELDS"),
        (_observation(value={"amount": "0.00", "currency": "USD", "period_start": "2026-01-01", "period_end": "2026-01-02"}), "INVALID_VALUE"),
        ('{"value":{"remaining":"1","remaining":"2"}}', "DUPLICATE_FIELD"),
        (" " * 8193, "INPUT_LIMIT"),
        ("[" * 1500, "INVALID_JSON"),
    ],
)
def test_operator_observation_rejections_are_fixed_codes(observation_cli, value, code) -> None:
    _project, _config, report, enter = observation_cli
    assert enter(value) == (1, {"status": "REJECTED", "code": code})
    assert report()[1]["operator_observations"] == {"state": "UNKNOWN", "entries": []}


def test_operator_observation_history_corruption_hides_previous_values(observation_cli) -> None:
    project, _config, report, enter = observation_cli
    assert enter(_observation(), "--task", "missing")[1]["code"] == "TASK_SCOPE_UNSUPPORTED"
    assert enter(_observation())[0] == 0
    store = Store(cli_module.db_path(project))
    try:
        with store.conn:
            store.conn.execute("UPDATE audit_events SET payload=? WHERE event_type=?", ("private invalid data", OPERATOR_OBSERVATION))
    finally:
        store.close()
    assert report()[1]["operator_observations"] == {"state": "UNKNOWN", "entries": []}
    assert enter(_observation(2))[0] == 1


def test_operator_observation_missing_current_receipt_does_not_restore_superseded_value(observation_cli) -> None:
    project, _config, report, enter = observation_cli
    original = _observation()
    correction = _observation(2, supersedes=original["entry_id"], value={**original["value"], "amount": "1"})
    latest = _observation(3, supersedes=correction["entry_id"], value={**original["value"], "amount": "0"})
    assert enter(original)[0] == enter(correction)[0] == enter(latest)[0] == 0
    store = Store(cli_module.db_path(project))
    try:
        with store.conn:
            store.conn.execute(
                "DELETE FROM audit_events WHERE rowid > (SELECT rowid FROM audit_events WHERE event_type=? "
                "AND json_extract(payload, '$.observation.entry_id')=?)",
                (OPERATOR_OBSERVATION, original["entry_id"]),
            )
    finally:
        store.close()
    assert report()[1]["operator_observations"] == {"state": "UNKNOWN", "entries": []}
    assert enter(original)[0] == 1


def test_operator_observation_replay_is_atomic_across_store_connections(observation_cli, tmp_path: Path) -> None:
    project, _config, report, _enter = observation_cli
    report()
    db = cli_module.db_path(project)
    path = tmp_path / "same-entry.json"
    path.write_text(json.dumps(_observation()), encoding="utf-8")
    start = threading.Barrier(2)
    outcomes: list[str] = []

    def submit() -> None:
        session = Store(db)
        try:
            start.wait(timeout=5)
            outcomes.append(import_operator_observation(session, path, {"fixture"}))
        finally:
            session.close()

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(outcomes) == ["ALREADY_IMPORTED", "IMPORTED"]
    assert len(report()[1]["operator_observations"]["entries"]) == 1


def _events(store: Store, event_type: str) -> list[dict]:
    return [json.loads(r[0]) for r in store.conn.execute("SELECT payload FROM audit_events WHERE event_type=? ORDER BY created_at, rowid", (event_type,))]


# -------------------------------------------------------------------------------------------------------------------------------
# usage honesty


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ('{"type":"result","usage":{"input_tokens":100,"output_tokens":20,"cache_read_input_tokens":60}}', Usage(100, 20, 60)),
        ('{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":2}}\n{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":3}}', Usage(15, 5, None)),
        ('{"text":"ok","usage":{"prompt_tokens":7,"completion_tokens":4}}', Usage(7, 4, None)),
        ("tokens used: 12,345", Usage()),  # free text is not parsed: unknown, not guessed
        ('{"usage":{"input_tokens":1}}\n{"usage":{"input_tokens":2}}', Usage()),  # several unlabelled blocks: ambiguous, so unknown
        ('{"type":"result","usage":{"input_tokens":-5,"output_tokens":true}}', Usage()),  # invalid counts are not usage
        ("", Usage()),
    ],
)
def test_usage_is_extracted_only_when_unambiguous_and_unknown_is_never_zero(stdout: str, expected: Usage) -> None:
    usage = extract_usage(stdout)
    assert usage == expected
    if not expected.reported:
        assert usage.input is None and usage.output is None and usage.cached_input is None and not usage.reported


def test_structured_request_cost_and_identity_receipts_are_preserved_without_price_inference() -> None:
    usage = extract_usage(json.dumps({
        "type": "result",
        "model": "fixture-model-v2",
        "runtime": "fixture-cli/1.4",
        "execution_id": "run-fixture-7",
        "usage": {
            "input_tokens": 10,
            "output_tokens": 2,
            "request_count": 1,
            "cost": {"amount": "0.012300", "currency": "usd"},
        },
    }))

    assert usage == Usage(10, 2, None, 1, "0.012300", "USD", "fixture-model-v2", "fixture-cli/1.4", "run-fixture-7")
    assert usage.to_dict()["cost"] == {"amount": "0.012300", "currency": "USD", "reported": True}

    identity_only = extract_usage(json.dumps({"type": "result", "model": "m", "usage": {}}))
    assert identity_only.model == "m" and not identity_only.reported and identity_only.telemetry_reported


@pytest.mark.parametrize(
    "cost",
    [
        {"amount": 0.25, "currency": "USD"},  # JSON float cannot prove source precision
        {"amount": "-1", "currency": "USD"},
        {"amount": "1.0", "currency": ""},
        {"amount": "not-a-number", "currency": "USD"},
        {"amount": "1E+1000000", "currency": "USD"},
        {"amount": "1" * 81, "currency": "USD"},
        {"amount": "1.25", "currency": "USD", "reported": False},
        {"amount": "1.25", "currency": "USD", "reported": "true"},
    ],
)
def test_untrustworthy_cost_shapes_remain_unknown(cost: dict[str, object]) -> None:
    usage = extract_usage(json.dumps({"type": "result", "usage": {"cost": cost}}))
    assert usage.cost_amount is None and usage.cost_currency is None and not usage.telemetry_reported


def test_provider_usage_extraction_respects_explicit_field_provenance() -> None:
    usage = extract_usage(json.dumps({
        "type": "result", "model": "configured-model", "runtime": "fixture-cli/1.4",
        "provenance": {"input": "PROVIDER_REPORTED", "output": "OPERATOR_INPUT", "runtime": "PROVIDER_REPORTED"},
        "usage": {
            "input_tokens": 99, "output_tokens": 0, "cached_input_tokens": 14, "request_count": 4,
            "cost": {"amount": "7.25", "currency": "USD", "reported": True},
            "provenance": {
                "input": "OPERATOR_INPUT", "output": "PROVIDER_REPORTED", "requests": "CALCULATED_ESTIMATE",
                "cost": "UNAVAILABLE", "model": "OPERATOR_INPUT", "runtime": "PROVIDER_REPORTED",
            },
        },
    }))

    assert usage == Usage(output=0, runtime="fixture-cli/1.4")


def test_usage_identities_fall_back_to_eligible_nested_aliases() -> None:
    usage = extract_usage(json.dumps({
        "type": "result", "model": "configured-model", "runtime": "configured-runtime",
        "execution_id": "configured-execution",
        "provenance": dict.fromkeys(("model", "runtime", "provider_execution_id"), "OPERATOR_INPUT"),
        "usage": {
            "model_id": "observed-model", "runtime_name": "observed-runtime", "run_id": "observed-execution",
            "provenance": dict.fromkeys(("model", "runtime", "provider_execution_id"), "PROVIDER_REPORTED"),
        },
    }))

    assert usage == Usage(model="observed-model", runtime="observed-runtime", provider_execution_id="observed-execution")


def test_nested_usage_provenance_vetoes_ineligible_identity_aliases() -> None:
    usage = extract_usage(json.dumps({
        "model": "envelope-model", "runtime_name": "envelope-runtime", "run_id": "envelope-execution",
        "provenance": dict.fromkeys(("model", "runtime", "provider_execution_id"), "PROVIDER_REPORTED"),
        "usage": {
            "model": "nested-model", "runtime": "nested-runtime", "execution_id": "nested-execution",
            "provenance": dict.fromkeys(("model", "runtime", "provider_execution_id"), "OPERATOR_INPUT"),
        },
    }))

    assert usage == Usage()


@pytest.mark.parametrize("envelope_declares_model", [False, True])
def test_legacy_identity_alias_does_not_override_explicit_usage_identity(envelope_declares_model) -> None:
    receipt = {
        "type": "result", "model": "envelope-model",
        "usage": {"model": "observed-model", "provenance": {"model": "PROVIDER_REPORTED"}},
    }
    if envelope_declares_model:
        receipt["provenance"] = {"model": "PROVIDER_REPORTED"}

    usage = extract_usage(json.dumps(receipt))

    assert usage.model == (None if envelope_declares_model else "observed-model")


@pytest.mark.parametrize("reported", [False, "true", None])
@pytest.mark.parametrize("has_provenance", [False, True])
def test_unreported_tokens_do_not_hide_independent_request_cost_receipts(reported, has_provenance) -> None:
    fields = {
        "input": 99, "output": 73, "cached_input_tokens": 31, "requests": 0,
        "cost": {"amount": "0", "currency": "USD", "reported": True}, "reported": reported,
    }
    if has_provenance:
        fields["provenance"] = dict.fromkeys(("input", "output", "cached_input", "requests", "cost"), "PROVIDER_REPORTED")

    usage = extract_usage(json.dumps({"type": "result", "usage": fields}))

    assert usage == Usage(requests=0, cost_amount="0", cost_currency="USD")


@pytest.mark.parametrize("earlier_type", ["result", "turn.completed"])
@pytest.mark.parametrize("final", [
    {"usage": {"input": 1, "reported": False}},
    {"usage": {"cost": {"amount": "1.25", "currency": "USD", "reported": False}}},
    {"usage": {"input": 1, "provenance": {"input": "OPERATOR_INPUT"}}},
    {"usage": {}, "model": "configured-model", "provenance": {"model": "OPERATOR_INPUT"}},
    {"usage": None, "provenance": {"input": "UNAVAILABLE"}},
    {"usage": [], "provenance": {"input": "UNAVAILABLE"}},
    {"usage": "malformed", "provenance": {"input": "UNAVAILABLE"}},
])
def test_explicit_final_nonreporting_overrides_earlier_usage(earlier_type, final) -> None:
    earlier = {
        "type": earlier_type, "usage": {"input_tokens": 7, "cost": {"amount": "2", "currency": "USD"}},
    }
    text = "\n".join(json.dumps(event) for event in (earlier, {"type": "result", **final}))

    assert extract_usage(text) == Usage()


@pytest.mark.parametrize("earlier_type", ["result", "turn.completed"])
def test_legacy_empty_final_allows_earlier_usage(earlier_type) -> None:
    text = "\n".join(json.dumps(event) for event in (
        {"type": earlier_type, "usage": {"input_tokens": 7}}, {"type": "result", "usage": {}},
    ))

    assert extract_usage(text) == Usage(input=7)


def test_unrelated_envelope_provenance_without_usage_does_not_hide_single_usage_block() -> None:
    text = "\n".join(json.dumps(event) for event in (
        {"usage": {"input_tokens": 7}}, {"type": "log", "provenance": {"severity": "OPERATOR_INPUT"}},
    ))

    assert extract_usage(text) == Usage(input=7)


def test_turn_costs_sum_only_when_every_turn_reports_the_same_currency() -> None:
    same = "\n".join([
        json.dumps({"type": "turn.completed", "model": "m", "usage": {"requests": 1, "cost": {"amount": "0.10", "currency": "USD"}}}),
        json.dumps({"type": "turn.completed", "model": "m", "usage": {"requests": 2, "cost": {"amount": "0.20", "currency": "USD"}}}),
    ])
    mixed = same.replace('"USD"', '"EUR"', 1)

    assert extract_usage(same) == Usage(None, None, None, 3, "0.30", "USD", "m")
    assert extract_usage(mixed).cost_amount is None


def test_provider_cost_sums_preserve_precision_across_turns_and_invocations() -> None:
    large = "9876543210987654321098765432101234567890.1234"
    small = "0.000000000000000000000000000000000000005"
    expected = "9876543210987654321098765432101234567890.123400000000000000000000000000000000005"
    records = [
        {"type": "turn.completed", "usage": {"cost": {"amount": amount, "currency": "USD"}}}
        for amount in (large, small)
    ]
    receipt = extract_usage("\n".join(json.dumps(record) for record in records))
    assert receipt.cost_amount == expected
    calls = [{"usage": Usage(cost_amount=amount, cost_currency="USD").to_dict()} for amount in (large, small)]
    assert usage_totals(calls)["costs"] == [{"currency": "USD", "amount": expected}]


def test_a_large_turn_rollup_remains_an_exact_reported_cost() -> None:
    amounts = ("9" * 80, "0." + "0" * 76 + "1")
    records = [
        {"type": "turn.completed", "usage": {"cost": {"amount": amount, "currency": "USD"}}}
        for amount in amounts
    ]
    receipt = extract_usage("\n".join(json.dumps(record) for record in records))
    exact = amounts[0] + amounts[1][1:]
    assert receipt.cost_amount == exact
    totals = usage_totals([{"usage": receipt.to_dict()}])
    assert totals["cost_calls_reporting"] == 1
    assert totals["costs"] == [{"currency": "USD", "amount": exact}]


def test_totals_count_only_reported_calls_and_say_how_many_were_unknown() -> None:
    calls = [
        {"usage": Usage(100, 20, 60).to_dict()}, {"usage": Usage().to_dict()}, {"usage": Usage(50, None, None).to_dict()}, {},
    ]
    totals = usage_totals(calls)
    assert (totals["input"], totals["output"], totals["cached_input"]) == (150, 20, 60)
    assert totals["calls_reporting"] == 2 and totals["calls_unknown"] == 2
    unknown = usage_totals([{"usage": Usage().to_dict()}])
    assert (unknown["input"], unknown["output"], unknown["calls_reporting"], unknown["calls_unknown"]) == (None, None, 0, 1)
    assert unknown["requests"] is None and unknown["costs"] == []


def test_totals_keep_currencies_separate_and_report_field_coverage() -> None:
    calls = [
        {"usage": Usage(requests=1, cost_amount="1.20", cost_currency="USD").to_dict()},
        {"usage": Usage(requests=2, cost_amount="0.80", cost_currency="USD").to_dict()},
        {"usage": Usage(cost_amount="3", cost_currency="EUR").to_dict()},
        {"usage": Usage().to_dict()},
    ]

    totals = usage_totals(calls)

    assert totals["requests"] == 3 and totals["request_calls_reporting"] == 2 and totals["request_calls_unknown"] == 2
    assert totals["costs"] == [{"currency": "EUR", "amount": "3"}, {"currency": "USD", "amount": "2.00"}]
    assert totals["cost_calls_reporting"] == 3 and totals["cost_calls_unknown"] == 1
    assert totals["cost_comparable"] is False


def test_recorded_usage_survives_the_audit_redactor_and_nothing_private_is_stored(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.sqlite3")
    store.migrate()
    store.upsert_task("t", source_id="T")
    record_provider_call(
        store, task_id="T", purpose="review", provider="claude", outcome="failed", duration_seconds=1.23456, candidate_sha="a" * 40,
        reason="timed out waiting for fixture db_engine at 10.0.0.7 after 600s sk-secret-0000", usage=Usage(120, 30, 80),
    )
    record_provider_call(store, task_id="T", purpose="implementation", provider="codex", outcome="succeeded", duration_seconds=2.0)
    first, second = _events(store, PROVIDER_CALL)

    assert first["usage"] == Usage(120, 30, 80).to_dict()  # not ***REDACTED***
    assert second["usage"] == Usage().to_dict()
    assert first["duration_seconds"] == 1.235 and first["purpose"] == "review"
    assert first["failure_class"].startswith("timed out waiting for fixture db_engine at #.#.#.# after #s")
    assert len(first["failure_class"]) <= 80  # bounded: a class label, not a log
    assert set(first) == {"task_id", "candidate_sha", "provider", "purpose", "outcome", "failure_class", "duration_seconds", "usage"}
    assert second["failure_class"] is None


def test_equivalent_failures_compare_equal_across_candidates_and_numbers() -> None:
    assert failure_class("gate timed out after 600s on abcdef1234567") == failure_class("gate timed out after 900s on 0123456789abcd")
    calls = [{"outcome": "failed", "failure_class": "x"}, {"outcome": "succeeded"}, {"outcome": "failed", "failure_class": "y"},
             {"outcome": "timeout", "failure_class": "y"}, {"outcome": "failed", "failure_class": "y"}]
    assert equivalent_failure_streak(calls) == (3, "y")  # a success ends a streak; a different failure class starts a new one


# -------------------------------------------------------------------------------------------------------------------------------
# the real adapters record what they spend


def _repo_rig(tmp_path: Path, provider_body: str, reviewer=None) -> CompletionRig:
    rig = CompletionRig(tmp_path, reviewer or FakeReviewAdapter("claude"), integration_ref="refs/heads/integration")
    (tmp_path / "provider.py").write_text(provider_body, encoding="utf-8")
    rig.coordinator.executor = RuntimeCommandAdapter(name="codex", command=(PY, str(tmp_path / "provider.py")))
    return rig


REPORTING_PROVIDER = (
    "import json, pathlib\n"
    "pathlib.Path('docs/a.md').write_text('implemented')\n"
    "print(json.dumps({'type': 'result', 'usage': {'input_tokens': 900, 'output_tokens': 100, 'cache_read_input_tokens': 700}}))\n"
)


def test_the_real_implementation_adapter_records_one_call_with_reported_usage(tmp_path: Path) -> None:
    rig = _repo_rig(tmp_path, REPORTING_PROVIDER)

    rig.tick(1)

    call, = provider_calls(rig.store, TASK)
    assert call["purpose"] == "implementation" and call["provider"] == "codex" and call["outcome"] == "succeeded"
    assert call["candidate_sha"] == rig.store.latest_candidate(TASK)["sha"] and call["duration_seconds"] >= 0
    assert call["usage"] == Usage(900, 100, 700).to_dict()


def test_a_provider_that_reports_nothing_is_recorded_as_unknown_not_zero(tmp_path: Path) -> None:
    rig = _repo_rig(tmp_path, "import pathlib\npathlib.Path('docs/a.md').write_text('implemented')\n")

    rig.tick(1)

    call, = provider_calls(rig.store, TASK)
    assert call["usage"]["reported"] is False and call["usage"]["input"] is None and call["usage"]["output"] is None
    report = efficiency_report(rig.store)
    assert report["totals"]["usage"]["calls_unknown"] == 1 and report["totals"]["usage"]["input"] is None


def test_a_failed_implementation_is_recorded_with_its_failure_class_and_the_remediation_purpose(tmp_path: Path) -> None:
    rig = _repo_rig(tmp_path, "pass\n")  # exits 0, changes nothing

    rig.tick(1)
    rig.store.add_remediation_attempt  # noqa: B018 - the attribute exists on the real store (guards against a renamed API)
    first = provider_calls(rig.store, TASK)[-1]
    assert first["outcome"] == "failed" and first["failure_class"] == "no_implementation_change" and first["purpose"] == "implementation"


def test_review_attempts_are_recorded_per_call_with_usage_noted_by_the_adapter(tmp_path: Path) -> None:
    review = (
        "import json\nprint(json.dumps({'text': '{\"decision\":\"PASS\"}', 'usage': {'input_tokens': 300, 'output_tokens': 40}}))\n"
    )
    (tmp_path / "reviewer.py").write_text(review, encoding="utf-8")
    reviewer = RuntimeCommandAdapter(name="claude", command=(PY, str(tmp_path / "reviewer.py")))
    rig = _repo_rig(tmp_path, REPORTING_PROVIDER, reviewer=reviewer)

    rig.tick(3)  # implement, validate, review

    calls = provider_calls(rig.store, TASK)
    assert [c["purpose"] for c in calls] == ["implementation", "review"]
    assert calls[1]["provider"] == "claude" and calls[1]["outcome"] == "succeeded", calls[1]
    assert calls[1]["usage"] == Usage(300, 40).to_dict()  # cached: unknown, not 0


def test_a_fake_reviewer_that_cannot_report_usage_is_still_counted_with_unknown_usage(tmp_path: Path) -> None:
    rig = _repo_rig(tmp_path, REPORTING_PROVIDER)
    rig.tick(3)
    review, = [c for c in provider_calls(rig.store, TASK) if c["purpose"] == "review"]
    assert review["usage"]["reported"] is False


# -------------------------------------------------------------------------------------------------------------------------------
# stage transitions, validation reuse and the report


def test_stage_transitions_and_check_reuse_are_reported_per_task(tmp_path: Path) -> None:
    rig = _repo_rig(tmp_path, REPORTING_PROVIDER)
    rig.tick(3)
    rig.store.add_evidence(TASK, "e" * 40, EvidenceKind.VALIDATION, EvidenceStatus.PASSED, {
        "validation_reuse": {"ran": ["unit"], "reused": [{"gate": "lint", "from": "x"}, {"gate": "types", "from": "x"}]}})

    task, = efficiency_report(rig.store)["tasks"]

    assert task["task_id"] == TASK and task["provider_attempts"] == 2 and task["attempts_by_purpose"] == {"implementation": 1, "review": 1}
    assert task["stage_transitions"] >= 3 and task["checks_reused"] >= 2 and task["validation_seconds"] >= 0
    assert {t["from"] for t in _events(rig.store, "stage.transition")} >= {"IMPLEMENT", "VALIDATE"}


def test_report_groups_provider_receipts_by_objective_task_role_provider_and_window(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.sqlite3")
    store.migrate()
    store.upsert_task("first", source_id="T1")
    store.upsert_task("second", source_id="T2")
    store.save_objective("O1", "Objective", {"tasks": [{"id": "T1"}, {"id": "T2"}]})
    record_provider_call(
        store,
        task_id="T1",
        purpose="implementation",
        provider="codex",
        outcome="succeeded",
        duration_seconds=1,
        usage=Usage(10, 2, requests=1, cost_amount="0.10", cost_currency="USD"),
    )
    record_provider_call(
        store,
        task_id="T2",
        purpose="review",
        provider="claude",
        outcome="succeeded",
        duration_seconds=1,
        usage=Usage(5, 1, requests=1),
    )

    report = efficiency_report(store, since=0, until=9_999_999_999)

    assert report["project_scope"] == "current_store"
    assert report["window"] == {"since": 0, "until": 9_999_999_999}
    assert [(row["provider"], row["provider_attempts"]) for row in report["by_provider"]] == [("claude", 1), ("codex", 1)]
    assert [(row["role"], row["provider_attempts"]) for row in report["by_role"]] == [("implementation", 1), ("review", 1)]
    objective, = report["by_objective"]
    assert objective["objective_id"] == "O1" and objective["task_ids"] == ["T1", "T2"]
    assert objective["usage"]["input"] == 15 and objective["usage"]["costs"] == [{"currency": "USD", "amount": "0.10"}]
    store.close()


def test_field_provenance_and_partial_coverage_remain_truthful() -> None:
    usage = Usage(0, None, 4, model="reported-model")
    receipt = usage.to_dict()
    assert receipt["provenance"]["input"] == "PROVIDER_REPORTED"
    assert receipt["provenance"]["output"] == "UNAVAILABLE"
    assert receipt["provenance"]["model"] == "PROVIDER_REPORTED"
    assert receipt["provenance"]["cost"] == "UNAVAILABLE"
    historical = {key: value for key, value in receipt.items() if key != "provenance"}
    totals = usage_totals([{"usage": receipt}, {"usage": historical}, {}])
    assert totals["input"] == 0 and totals["output"] is None
    assert totals["field_coverage"]["input"] == {"calls_reporting": 2, "calls_unknown": 1}
    assert totals["field_coverage"]["output"] == {"calls_reporting": 0, "calls_unknown": 3}


def test_totals_accept_only_explicit_provider_fields_or_historical_usage() -> None:
    mixed = {
        "reported": True, "input": 199, "output": 0, "cached_input": 35, "requests": 5,
        "cost": {"amount": "7.25", "currency": "USD", "reported": True},
        "provenance": {
            "input": "OPERATOR_INPUT", "output": "PROVIDER_REPORTED",
            "cached_input": "UNAVAILABLE", "requests": "CALCULATED_ESTIMATE", "cost": "BILLING_STATEMENT",
        },
    }
    history = {
        "reported": True, "input": 3, "requests": 0,
        "cost": {"amount": "0", "currency": "USD"},
    }
    false_cost = {
        "cost": {"amount": "6.50", "currency": "EUR", "reported": False},
        "provenance": {"cost": "PROVIDER_REPORTED"},
    }
    totals = usage_totals([
        {"usage": mixed}, {"usage": history}, {"usage": false_cost},
        {"usage": {**history, "provenance": {}}},
        {"usage": {**history, "provenance": "PROVIDER_REPORTED"}},
        {"usage": {**history, "provenance": None}},
    ])

    assert (totals["input"], totals["output"], totals["cached_input"]) == (3, 0, None)
    assert totals["calls_reporting"] == 2 and totals["calls_unknown"] == 4
    assert totals["field_coverage"] == {
        "input": {"calls_reporting": 1, "calls_unknown": 5},
        "output": {"calls_reporting": 1, "calls_unknown": 5},
        "cached_input": {"calls_reporting": 0, "calls_unknown": 6},
    }
    assert totals["requests"] == 0 and totals["request_calls_reporting"] == 1 and totals["request_calls_unknown"] == 5
    assert totals["costs"] == [{"amount": "0", "currency": "USD"}]
    assert totals["cost_calls_reporting"] == 1 and totals["cost_calls_unknown"] == 5


def test_current_merge_metrics_do_not_infer_delivery_from_done_or_call_success(tmp_path):
    from stagemesh.domain import Stage

    store = Store(tmp_path / "legacy.db")
    store.migrate()
    store.upsert_task("task", source_id="T1")
    store.advance_task("T1", Stage.DONE)
    record_provider_call(store, task_id="T1", purpose="implementation", provider="worker",
                         outcome="succeeded", duration_seconds=1)
    try:
        report = efficiency_report(store)
        delivery = report["current_merge_verification"]
        assert delivery["verified_task_count"] == delivery["unique_pr_count"] == 0
        assert delivery["unverifiable_task_count"] == 1
        assert report["tasks"][0]["current_merge_verification"]["state"] == "UNVERIFIABLE"
    finally:
        store.close()


def test_current_merge_metrics_preserve_existing_transaction_without_verification(tmp_path, monkeypatch):
    from stagemesh import exact_delivery

    store = Store(tmp_path / "project" / ".stagemesh" / "state.db")
    store.migrate()
    store.upsert_task("task", source_id="T1")
    candidate = "a" * 40
    store.add_candidate("T1", candidate, "synthetic", durable_handoff=True)
    store.add_audit_event("delivery.pr_merged_observed", {
        "task_id": "T1", "candidate_sha": candidate, "repository": "o/r", "pr": 1,
    })
    monkeypatch.setattr(exact_delivery, "verified_merge", lambda *args, **kwargs: pytest.fail("verification entered existing transaction"))
    try:
        with store.conn.atomic():
            before = list(store.conn.iterdump())
            metric = efficiency_report(store, ["T1"])["current_merge_verification"]
            assert metric["verified_task_count"] == 0 and metric["unverifiable_task_count"] == 1
            assert store.conn.in_transaction
            assert list(store.conn.iterdump()) == before
        assert not store.conn.in_transaction
    finally:
        store.close()


def test_merge_approval_read_only_option_preserves_operational_refusal_audit(tmp_path):
    from stagemesh import exact_delivery

    project = tmp_path / "project"
    (project / ".stagemesh").mkdir(parents=True)
    (project / ".stagemesh/config.json").write_text('{"approval_authority": invalid}', encoding="utf-8")
    store = Store(project / ".stagemesh/state.db")
    store.migrate()
    store.upsert_task("task", source_id="T1")
    try:
        before = list(store.conn.iterdump())
        with pytest.raises(exact_delivery.ExactDeliveryError, match="delivery_approval_missing"):
            exact_delivery._approval_receipt(store, project, "T1", "a" * 40, record_refusal=False)
        assert list(store.conn.iterdump()) == before
        with pytest.raises(exact_delivery.ExactDeliveryError, match="delivery_approval_missing"):
            exact_delivery._approval_receipt(store, project, "T1", "a" * 40)
        assert list(store.conn.iterdump()) != before
    finally:
        store.close()


@pytest.mark.parametrize("receipt", ["malformed", "duplicate_keys", "duplicate_observations", "wrong_candidate"])
def test_current_merge_metrics_refuse_damaged_or_ambiguous_observations(tmp_path, receipt):
    project = tmp_path / "project"
    store = Store(project / ".stagemesh/state.db")
    store.migrate()
    store.upsert_task("task", source_id="T1")
    candidate = "a" * 40
    store.add_candidate("T1", candidate, "synthetic", durable_handoff=True)
    payload = {"task_id": "T1", "candidate_sha": candidate, "repository": "o/r", "pr": 1}
    store.add_audit_event("delivery.pr_merged_observed", payload)
    if receipt == "duplicate_observations":
        store.add_audit_event("delivery.pr_merged_observed", payload)
    else:
        raw = "{" if receipt == "malformed" else ('{"task_id":"T1","task_id":"T1"}' if receipt == "duplicate_keys" else json.dumps({**payload, "candidate_sha": "b" * 40}))
        store.conn.execute("UPDATE audit_events SET payload=? WHERE event_type='delivery.pr_merged_observed'", (raw,))
        store.conn.commit()
    try:
        before = list(store.conn.iterdump())
        metric = efficiency_report(store, ["T1"])["current_merge_verification"]
        assert metric["verified_task_count"] == 0 and metric["unverifiable_task_count"] == 1
        assert list(store.conn.iterdump()) == before
    finally:
        store.close()


def test_current_merge_metrics_verify_real_frozen_authority_read_only(tmp_path, monkeypatch):
    from autonomy_support import add_passing_evidence, contract_binding_args
    from test_exact_delivery import ExactTransport
    from test_run_ready import _register_workload_task
    from test_workload_preflight import _full_fixture

    from stagemesh import exact_delivery
    from stagemesh.delivery_state import record_publication
    from stagemesh.domain import ExecutionKind, ExecutionStatus, Stage
    from stagemesh.git import GitWorkspace
    from stagemesh.github import GitHubClient
    from stagemesh.review_identity import command_snapshot, record_implementation_identity
    from stagemesh.task_sources import GitHubOutboundSync
    from stagemesh.workload_preflight import (
        freeze_workload_selection,
        preflight_workload,
        workload_identity,
    )

    fixture = _full_fixture(tmp_path)
    store, task = fixture.store, "task-0"
    _register_workload_task(store, task, "1000")
    freeze_workload_selection(fixture.project, store, task, workload_identity(preflight_workload(fixture.project, store), task))
    target = fixture.project / "generated/ts.test.js"
    target.parent.mkdir(exist_ok=True)
    target.write_text("// synthetic candidate\n", encoding="utf-8")
    git = GitWorkspace(fixture.project)
    git.run("add", "--", "generated/ts.test.js")
    git.run("commit", "-m", "synthetic candidate")
    candidate = git.run("rev-parse", "HEAD").stdout.strip()
    git.run("checkout", "--detach", fixture.base)
    contract = json.loads((fixture.project / ".stagemesh/contracts/task-0.json").read_text())
    version, contract_hash, canonical = contract_binding_args(contract)
    store.set_task_baseline(task, fixture.base)
    store.add_candidate(task, candidate, "synthetic", durable_handoff=True)
    implementation = store.start_execution(task_id=task, claim_id=None, kind=ExecutionKind.IMPLEMENTATION, actor="synthetic")
    store.finish_execution(implementation, ExecutionStatus.SUCCEEDED, candidate)
    record_implementation_identity(store, task, candidate, implementation, command_snapshot("synthetic", ["synthetic-tool"]))
    store.bind_contract(task, candidate, fixture.base, version, contract_hash, canonical)
    add_passing_evidence(store, task, candidate, baseline=fixture.base, contract=contract)
    binding = {"contract_version": version, "contract_hash": contract_hash, "baseline_sha": fixture.base, "candidate_sha": candidate}
    store.add_evidence(task, candidate, EvidenceKind.INTEGRATION, EvidenceStatus.PASSED, binding)
    store.advance_task(task, Stage.DONE)
    (fixture.project / ".stagemesh/config.json").write_text(json.dumps({
        "github": {"owner": "o", "repo": "r"}, "merging": {"required_checks": ["check"], "check_app_id": 42},
    }), encoding="utf-8")
    policy = exact_delivery.prepare_publication(store, task, candidate, "main")
    record_publication(store, task, "https://github.com/o/r/pull/236", candidate, "main", delivery_policy=policy)
    transport = ExactTransport(candidate)
    assert GitHubOutboundSync(store, GitHubClient("o", "r", transport)).reconcile_merged(task)
    monkeypatch.setattr(transport, "request", lambda *args, **kwargs: pytest.fail("report made hosting request"))
    row = store.conn.execute("SELECT id,payload,created_at FROM audit_events WHERE event_type='delivery.pr_merged_observed'").fetchone()
    at = float(row["created_at"])
    store.close()
    store = Store(fixture.store.db_path)
    try:
        before = list(store.conn.iterdump())
        report = efficiency_report(store, [task, task], since=at, until=at)
        assert report["current_merge_verification"]["verified_task_count"] == 1
        assert report["current_merge_verification"]["unique_pr_count"] == 1
        assert report["tasks"][0]["current_merge_verification"]["state"] == "CURRENTLY_VERIFIED_MERGED"
        assert report["tasks"][0]["current_merge_verification"]["recorded_implementation_transport"] == "synthetic"
        assert report["current_merge_verification"]["by_recorded_implementation_transport"] == [
            {"transport": "synthetic", "verified_task_count": 1},
        ]
        assert efficiency_report(store, [task], since=at, until=at) == report
        assert list(store.conn.iterdump()) == before
        publication = store.conn.execute("SELECT id,payload FROM audit_events WHERE event_type='delivery.pr_published'").fetchone()
        real_verifier = exact_delivery.verified_merge
        verified_new_receipt = []
        def replace_receipt_during_verification(*args, **kwargs):
            other = Store(store.db_path)
            try:
                changed_publication = json.loads(publication["payload"])
                changed_publication["pr_url"] = "https://github.com/o/r/pull/237"
                changed_merge = json.loads(row["payload"])
                changed_merge["pr"] = 237
                with other.conn.atomic():
                    other.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(changed_publication), publication["id"]))
                    other.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(changed_merge), row["id"]))
            finally:
                other.close()
            verified = real_verifier(*args, **kwargs)
            verified_new_receipt.append(verified)
            return verified
        with monkeypatch.context() as scoped:
            scoped.setattr(exact_delivery, "verified_merge", replace_receipt_during_verification)
            raced = efficiency_report(store, [task])["current_merge_verification"]
        assert verified_new_receipt == [True]  # real verification accepted the different, internally consistent receipt
        assert raced["verified_task_count"] == 0 and raced["unverifiable_task_count"] == 1
        assert not store.conn.in_transaction
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (publication["payload"], publication["id"]))
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (row["payload"], row["id"]))
        store.conn.commit()
        outside = efficiency_report(store, [task], since=at + 1)
        assert outside["current_merge_verification"]["no_observation_task_count"] == 1
        for field, value in [("repository", "other/repo"), ("merged_head_sha", "e" * 40), ("hosted_checks", {})]:
            payload = json.loads(row["payload"])
            payload[field] = value
            store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
            store.conn.commit()
            before = list(store.conn.iterdump())
            failed = efficiency_report(store, [task])["current_merge_verification"]
            assert failed["verified_task_count"] == 0 and failed["unverifiable_task_count"] == 1
            assert list(store.conn.iterdump()) == before
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (row["payload"], row["id"]))
        store.conn.commit()
        snapshot = fixture.path.read_bytes()
        fixture.path.unlink()
        assert efficiency_report(store, [task])["current_merge_verification"]["unverifiable_task_count"] == 1
        fixture.path.write_bytes(snapshot)
        store.add_candidate(task, "e" * 40, "synthetic", durable_handoff=True)
        assert efficiency_report(store, [task])["current_merge_verification"]["unverifiable_task_count"] == 1
    finally:
        store.close()


@pytest.mark.parametrize("count,p50,p95", [(0, None, None), (1, None, None), (2, 1.5, None), (19, 10, None), (20, 10.5, 19)])
def test_invocation_elapsed_quantiles_require_explicit_sample_thresholds(count, p50, p95):
    from stagemesh.efficiency import invocation_elapsed

    summary = invocation_elapsed([{"duration_seconds": n} for n in range(1, count + 1)])
    assert summary["sample_count"] == count and summary["missing_count"] == 0
    assert summary["sum_seconds"] == (sum(range(1, count + 1)) if count else None)
    assert summary["p50_seconds"] == p50 and summary["p95_seconds"] == p95
    assert summary["minimum_samples"] == {"p50": 2, "p95": 20}


def test_invocation_elapsed_rejects_invalid_values_without_inventing_zero():
    from stagemesh.efficiency import invocation_elapsed

    invalid = [None, True, False, -1, "2", float("inf"), -float("inf"), float("nan"), 10 ** 400]
    summary = invocation_elapsed([{"duration_seconds": value} for value in [0, *invalid]])
    assert summary["sample_count"] == 1 and summary["missing_count"] == len(invalid)
    assert summary["sum_seconds"] == 0 and summary["p50_seconds"] is None
    large = invocation_elapsed([{"duration_seconds": 1e308}] * 20)
    assert large["sum_seconds"] is None
    assert large["p50_seconds"] == large["p95_seconds"] == 1e308


@pytest.mark.parametrize("duration", [True, False, -1, "2", "bad", float("nan"), float("inf"), -float("inf"), 10 ** 400, None])
def test_recorded_invalid_elapsed_preserves_invocation_with_unknown_duration(tmp_path, duration):
    store = Store(tmp_path / "invalid-duration.db")
    store.migrate()
    store.upsert_task("task", source_id="T1")
    try:
        record_provider_call(store, task_id="T1", purpose="implementation", provider="worker",
                             outcome="failed", duration_seconds=duration)
        calls = provider_calls(store, "T1")
        assert len(calls) == 1 and calls[0]["duration_seconds"] is None
        summary = efficiency_report(store)["totals"]["invocation_elapsed"]
        assert summary["sample_count"] == 0 and summary["missing_count"] == 1
        assert summary["sum_seconds"] is None
    finally:
        store.close()


def test_invocation_elapsed_groups_use_recorded_window_and_survive_reopen(tmp_path):
    from stagemesh.efficiency import format_efficiency

    database = tmp_path / "elapsed.db"
    store = Store(database)
    store.migrate()
    store.upsert_task("task", source_id="T1")
    for at, seconds, purpose, outcome, model in [
        (9, 1000, "implementation", "failed", "outside"),
        (10, 0, "implementation", "succeeded", "m1"),
        (20, 8, "review", "failed", None),
        (21, 1000, "review", "failed", "outside"),
    ]:
        record_provider_call(store, task_id="T1", purpose=purpose, provider="worker", outcome=outcome,
                             duration_seconds=seconds, usage=Usage(model=model))
        store.conn.execute("UPDATE audit_events SET created_at=? WHERE rowid=(SELECT MAX(rowid) FROM audit_events)", (at,))
    store.conn.commit()
    before = list(store.conn.iterdump())
    expected = efficiency_report(store, ["T1"], since=10, until=20)
    assert list(store.conn.iterdump()) == before
    store.close()
    store = Store(database)
    try:
        report = efficiency_report(store, ["T1", "T1"], since=10, until=20)
        assert report == expected
        for summary in [report["totals"]["invocation_elapsed"], report["tasks"][0]["invocation_elapsed"], report["by_provider"][0]["invocation_elapsed"]]:
            assert summary["sum_seconds"] == 8 and summary["p50_seconds"] == 4
        assert {row["model"] for row in report["by_model"]} == {"m1", "unknown"}
        for grouping in ("by_role", "by_model", "by_outcome"):
            assert sum(row["invocation_elapsed"]["sample_count"] for row in report[grouping]) == 2
        assert "not wall time" in "\n".join(format_efficiency(report))
        assert efficiency_report(store, ["unrelated"])["totals"]["invocation_elapsed"]["sum_seconds"] is None
    finally:
        store.close()
    other = Store(tmp_path / "other.db")
    other.migrate()
    try:
        assert efficiency_report(other)["totals"]["invocation_elapsed"]["sample_count"] == 0
    finally:
        other.close()


def test_partial_turns_cannot_claim_complete_provider_reported_totals() -> None:
    first = {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}
    second = {"type": "turn.completed", "usage": {"output_tokens": 3}}
    usage = extract_usage("\n".join(map(json.dumps, [first, second])))
    assert usage.input is None and usage.output == 5
    assert usage.to_dict()["provenance"]["input"] == "UNAVAILABLE"
    assert extract_usage("\n".join(map(json.dumps, [first, {"type": "turn.completed"}]))).input is None
    final = {"type": "result", "usage": {"input_tokens": 15, "output_tokens": 5}}
    assert extract_usage("\n".join(map(json.dumps, [first, second, final]))) == Usage(15, 5)


def test_partial_turn_identity_cannot_allocate_unknown_model_usage() -> None:
    first = {"type": "turn.completed", "model": "known-model", "usage": {"input_tokens": 10}}
    second = {"type": "turn.completed", "usage": {"input_tokens": 20}}
    usage = extract_usage("\n".join(map(json.dumps, [first, second])))
    assert usage.input == 30 and usage.model is None
    assert usage.to_dict()["provenance"]["model"] == "UNAVAILABLE"
    second["model"] = "different-model"
    assert extract_usage("\n".join(map(json.dumps, [first, second]))).model is None
    second["model"] = "known-model"
    assert extract_usage("\n".join(map(json.dumps, [first, second]))).model == "known-model"


def test_model_and_recorded_outcome_rollups_survive_restart_without_acceptance_inference(tmp_path: Path) -> None:
    from stagemesh.efficiency import format_efficiency

    database = tmp_path / "receipts.sqlite3"
    store = Store(database)
    store.migrate()
    store.upsert_task("first", source_id="T1")
    for outcome, usage in [
        ("succeeded", Usage(10, model="shared-model", cost_amount="0.20", cost_currency="USD")),
        ("failed", Usage(5, model="shared-model", cost_amount="0.10", cost_currency="USD")),
        ("cancelled", Usage(cost_amount="2", cost_currency="EUR")),
    ]:
        record_provider_call(store, task_id="T1", purpose="implementation", provider="transport",
                             outcome=outcome, duration_seconds=1, usage=usage)
    expected = efficiency_report(store)
    store.close()
    store = Store(database)
    report = efficiency_report(store, task_ids=["T1", "T1"])
    assert report == expected
    models = {row["model"]: row for row in report["by_model"]}
    assert models["shared-model"]["provider_attempts"] == 2
    assert models["unknown"]["usage"]["input"] is None
    outcomes = {row["outcome"]: row for row in report["by_outcome"]}
    assert outcomes["failed"]["usage"]["costs"] == [{"currency": "USD", "amount": "0.10"}]
    assert outcomes["succeeded"]["provider_attempts"] == 1
    assert "model publisher" in report["note"]
    assert any("invocation outcome failed" in line for line in format_efficiency(report))
    assert efficiency_report(store, task_ids=["unrelated"])["by_model"] == []
    store.close()


def test_the_efficiency_command_prints_honest_totals(tmp_path: Path, capsys) -> None:
    rig = _repo_rig(tmp_path, REPORTING_PROVIDER)
    rig.tick(1)
    rig.store.close()

    assert cli_module.main(["--project", str(rig.project), "efficiency"]) == 0
    out = capsys.readouterr().out
    assert "provider attempts: 1" in out and "input 900, output 100, cached input 700" in out and "1 call(s) reported, 0 unknown" in out
    assert cli_module.main(["--project", str(rig.project), "efficiency", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["totals"]["provider_attempts"] == 1


def test_efficiency_cli_and_budget_share_verified_usage_coverage(tmp_path: Path, capsys) -> None:
    project = tmp_path / "project"
    policy = BudgetPolicy(max_reported_usage_per_task=10)
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        store.migrate()
        task = store.upsert_task("work", source_id="T1")
        store.add_audit_event(PROVIDER_CALL, {
            "task_id": task, "provider": "fixture", "purpose": "implementation", "outcome": "succeeded",
            "usage": {
                "reported": True, "input": 199, "output": 3,
                "cost": {"amount": "7.25", "currency": "USD", "reported": False},
                "provenance": {"input": "OPERATOR_INPUT", "output": "PROVIDER_REPORTED", "cost": "PROVIDER_REPORTED"},
            },
        })
        assert check_task_budget(store, task, policy) is None
        record_provider_call(
            store, task_id=task, provider="fixture", purpose="implementation", outcome="succeeded",
            duration_seconds=1, usage=Usage(input=7),
        )
        verdict = check_task_budget(store, task, policy)
        assert verdict is not None and verdict.exceeded == "reported_usage" and verdict.observed == 10
    finally:
        store.close()

    assert cli_module.main(["--project", str(project), "efficiency", "--json"]) == 0
    totals = json.loads(capsys.readouterr().out)["totals"]
    assert totals["provider_attempts"] == 2
    usage = totals["usage"]
    assert (usage["input"], usage["output"], usage["costs"]) == (7, 3, [])
    assert usage["field_coverage"]["input"] == {"calls_reporting": 1, "calls_unknown": 1}
    assert usage["cost_calls_unknown"] == 2


# -------------------------------------------------------------------------------------------------------------------------------
# budgets: persisted, stage-boundary, no weakening of validation


class LoopRig(CompletionRig):
    """A provider that never changes anything: the same equivalent failure on every admission.

    The category-specific repeat diagnosis is switched off so the generic budget is what is under test; the default configuration
    has both, and whichever fires first bounds the loop (`test_the_default_configuration_is_bounded_by_the_earlier_guard`).
    """

    def __init__(self, tmp_path: Path, policy: BudgetPolicy, *, diagnosis: bool = False):
        super().__init__(tmp_path, FakeReviewAdapter("claude"), integration_ref="refs/heads/integration")
        if not diagnosis:
            self.coordinator.diagnosis_policy = DiagnosisPolicy(repeat_threshold=99, stop_on_repeat=False)
        (tmp_path / "noop.py").write_text("pass\n", encoding="utf-8")
        self.coordinator.executor = SubprocessExecutor([PY, str(tmp_path / "noop.py")], name="codex")
        self.coordinator.budget_policy = policy

    def window(self, steps: int = 6) -> RunSummary:
        """One run window's worth of work on the task, on a freshly opened ledger (a restart)."""
        self.store.close()
        self.store = Store(self.project / ".stagemesh" / "stagemesh.sqlite3")
        self.store.migrate()
        self.coordinator.store = self.store
        summary = RunSummary(True, "UNSET", task_id=TASK)
        drive_task(self.store, self.project, self.coordinator, TASK, summary, max_steps=steps, global_health=False)
        return summary

    @property
    def spent(self) -> int:
        return len(provider_calls(self.store, TASK))


def test_equivalent_failures_stop_at_the_limit_across_windows_and_restarts(tmp_path: Path) -> None:
    rig = LoopRig(tmp_path, BudgetPolicy(max_equivalent_failures=3))

    outcomes = []
    for _ in range(5):  # five windows over the same failing task, each on a freshly opened ledger
        summary = rig.window()
        outcomes.append((summary.stop_reason, rig.spent))
        if rig.store.get_task(TASK)["status"] == TaskStatus.BLOCKED:
            break

    assert rig.spent == 3  # bounded: three identical failures, never a fourth blind attempt
    assert outcomes[-1][0] == "BLOCKED" and "budget_exhausted (equivalent_failures)" in summary.message
    assert "stagemesh retry-task" in summary.message and rig.store.get_task(TASK)["status"] == TaskStatus.BLOCKED
    blocker, = _events(rig.store, "task.budget_exhausted")
    assert blocker["observed"] == 3 and blocker["limit"] == 3
    classified = _events(rig.store, "task.block_classified")[-1]
    assert classified["failure_code"] == "budget_exhausted" and classified["kind"] == "BLOCKED_RECOVERABLE_OPERATIONAL"
    assert len(_events(rig.store, "task.budget_exhausted")) == 1  # one actionable blocker, not one per window


def test_the_budget_is_checked_only_between_stages_so_nothing_running_is_interrupted(tmp_path: Path) -> None:
    rig = LoopRig(tmp_path, BudgetPolicy(max_equivalent_failures=2))
    for _ in range(2):
        rig.window(steps=1)
    assert rig.spent == 2
    running_before = list(rig.store.running_executions())
    summary = rig.window(steps=1)

    assert summary.stop_reason == "BLOCKED" and summary.steps == []  # it never started another stage
    assert rig.spent == 2 and not running_before and not list(rig.store.running_executions())
    assert not rig.store.has_active_claim(TASK)


def test_a_fresh_start_by_the_operator_resets_the_task_counters_and_work_resumes(tmp_path: Path) -> None:
    rig = LoopRig(tmp_path, BudgetPolicy(max_equivalent_failures=2))
    for _ in range(4):
        rig.window(steps=1)
    assert rig.store.get_task(TASK)["status"] == TaskStatus.BLOCKED and rig.spent == 2

    assert rig.store.unblock_task(TASK)  # `stagemesh retry-task`
    assert check_task_budget(rig.store, TASK, rig.coordinator.budget_policy) is None
    rig.window(steps=1)

    assert rig.spent == 3  # exactly one more attempt was allowed, then the loop is bounded again


def test_the_per_task_call_budget_is_independent_of_the_failure_streak(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.sqlite3")
    store.migrate()
    store.upsert_task("t", source_id="T")
    for i in range(5):  # alternating outcomes: no streak, but a lot of spend
        record_provider_call(store, task_id="T", purpose="implementation", provider="codex", outcome="succeeded" if i % 2 else "failed",
                             reason=f"failure {i}x", duration_seconds=1.0, usage=Usage(100, 10, None))
    policy = BudgetPolicy(max_provider_calls_per_task=5, max_equivalent_failures=3)
    assert check_task_budget(store, "T", policy).exceeded == "provider_calls"
    assert check_task_budget(store, "T", BudgetPolicy(max_provider_calls_per_task=6, max_equivalent_failures=3)) is None
    usage_limit = check_task_budget(store, "T", BudgetPolicy(max_provider_calls_per_task=None, max_equivalent_failures=None, max_reported_usage_per_task=550))
    assert usage_limit.exceeded == "reported_usage" and "0 call(s) reported none" in usage_limit.detail
    store.close()


def test_unknown_usage_never_counts_toward_the_usage_budget(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.sqlite3")
    store.migrate()
    store.upsert_task("t", source_id="T")
    for _ in range(10):
        record_provider_call(store, task_id="T", purpose="implementation", provider="codex", outcome="succeeded", duration_seconds=1.0)
    assert check_task_budget(store, "T", BudgetPolicy(max_provider_calls_per_task=None, max_equivalent_failures=None, max_reported_usage_per_task=1)) is None
    store.close()


@pytest.fixture
def _quiet_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readiness, "check_runtime", lambda project: FRESH)
    monkeypatch.setattr(readiness, "active_cooldowns", lambda store, seconds: [])


def test_the_window_budget_stops_admission_at_a_wave_boundary(tmp_path: Path, _quiet_runtime) -> None:
    store, project = make_store(tmp_path, ["1"])
    for i in range(4):  # provider calls already spent in this window by earlier waves
        record_provider_call(store, task_id="1", purpose="implementation", provider="codex", outcome="failed", reason=f"r{i}", duration_seconds=1.0)
    rig = WaveRig(project, {})
    hooks = rig.hooks()
    hooks.repo_state = lambda: IN_SYNC
    config = load_config(project)
    config = type(config)(**{**config.__dict__, "budgets": type(config.budgets)(max_provider_calls_per_window=3)})
    options = rw.WindowOptions(report_path=tmp_path / "out.json", concurrency=1)
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", runtime=FRESH, list_prs=lambda p: [],
                           provider_check=OK_PROVIDERS, clock=Clock())
    # The calls above happened before this window started, so they are not this window's spend: the window runs normally.
    assert report.ok and rig.runs
    store.close()

    current = tmp_path / "current"
    current.mkdir()
    store, project = make_store(current, ["1", "2", "3"])
    rig2 = WaveRig(project, {})
    hooks2 = rig2.hooks()
    hooks2.repo_state = lambda: IN_SYNC
    config = load_config(project)
    config2 = type(config)(**{**config.__dict__, "budgets": type(config.budgets)(max_provider_calls_per_window=1)})
    admitted = threading.Barrier(2)
    work = threading.Lock()

    def spend(r, task_id):  # this window's own first wave spends past the limit (from the worker's own connection, like a child process)
        admitted.wait(timeout=10)  # both verification slots are in flight before either can consume the budget
        with work:  # keep the fixture's SQLite writes serialized; concurrent admission is what this test exercises
            worker = r.worker_store()
            try:
                record_provider_call(worker, task_id=task_id, purpose="implementation", provider="codex", outcome="succeeded", duration_seconds=1.0)
            finally:
                worker.close()
            return r.finish_done(task_id)

    rig2.behaviour = {"3": spend, "2": spend, "1": spend}
    report2 = rw.run_window(store, project, config2, rw.WindowOptions(report_path=tmp_path / "out2.json", concurrency=1, max_tasks=5), hooks2,
                            base_ref="refs/heads/main", runtime=FRESH, list_prs=lambda p: [], provider_check=OK_PROVIDERS, clock=Clock())
    assert report2.stop_reason and "provider-call budget reached for this window" in report2.stop_reason
    # Both already-admitted tasks finish their work and are preserved before publication; task 3 never starts after the boundary.
    assert sorted(rig2.runs) == ["1", "2"] and report2.counts() == {"open": 2, "not_started": 1}
    store.close()


def test_budget_configuration_is_validated_and_defaults_are_bounded(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["1"])
    config_path = project / ".stagemesh" / "config.json"
    base = json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    assert load_config(project).budgets.max_equivalent_failures == 5 and load_config(project).budgets.max_provider_calls_per_task == 30
    for bad in ({"max_equivalent_failures": 1}, {"max_provider_calls_per_task": -1}, {"max_provider_calls_per_task": "many"}, {"nope": 1}):
        config_path.write_text(json.dumps({**base, "budgets": bad}), encoding="utf-8")
        with pytest.raises(ConfigValidationError):
            load_config(project)
    config_path.write_text(json.dumps({**base, "budgets": {"max_equivalent_failures": 0, "max_provider_calls_per_task": 9, "max_reported_usage_per_task": 1000}}), encoding="utf-8")
    loaded = load_config(project).budgets
    assert (loaded.max_equivalent_failures, loaded.max_provider_calls_per_task, loaded.max_reported_usage_per_task) == (None, 9, 1000)
    assert BudgetPolicy.from_config(loaded).max_provider_calls_per_task == 9
    store.close()


def test_the_default_configuration_is_bounded_by_the_earlier_guard(tmp_path: Path) -> None:
    rig = LoopRig(tmp_path, BudgetPolicy(), diagnosis=True)  # default budget (5) plus the existing repeat diagnosis (2)
    for _ in range(6):
        rig.window()
        if rig.store.get_task(TASK)["status"] == TaskStatus.BLOCKED:
            break
    assert rig.store.get_task(TASK)["status"] == TaskStatus.BLOCKED and rig.spent <= 5


def _timed_execution(store, task_id, *, start, finish, kind="VALIDATION", status="SUCCEEDED"):
    from stagemesh.domain import ExecutionKind

    execution = store.start_execution(task_id=task_id, claim_id=None, kind=ExecutionKind.VALIDATION)
    # Corrupt and incomplete rows intentionally use the durable schema directly.
    store.conn.execute(
        "UPDATE executions SET kind=?, status=?, started_at=?, updated_at=?, actor=?, result=? WHERE id=?",
        (kind, status, start, finish, "private actor", "private result", execution),
    )
    store.conn.commit()
    return execution


def test_validation_report_honors_cutoff_and_does_not_time_incomplete_executions(tmp_path):
    from stagemesh.efficiency import task_efficiency

    store = Store(tmp_path / "timing.db")
    store.migrate()
    store.upsert_task("task", source_id="T1")
    for at in (9, 10, 20, 21):
        evidence = store.add_evidence("T1", "a" * 40, EvidenceKind.VALIDATION, EvidenceStatus.PASSED,
                                      {"validation_reuse": {"ran": ["unit"], "reused": ["lint"]}})
        store.conn.execute("UPDATE evidence SET created_at=? WHERE id=?", (at, evidence))
    store.conn.commit()
    for start, finish, status in [(10, 12, "SUCCEEDED"), (20, 20, "FAILED"), (21, 25, "SUCCEEDED"),
                                  (11, 18, "RUNNING"), (12, 19, "UNKNOWN"), (13, 22, "SUCCEEDED")]:
        _timed_execution(store, "T1", start=start, finish=finish, status=status)
    try:
        result = task_efficiency(store, "T1", since=10, until=20)
        assert (result["checks_executed"], result["checks_reused"]) == (2, 2)
        assert result["validation_seconds"] == 2
    finally:
        store.close()


def test_validation_report_missing_timing_is_unknown(tmp_path):
    from stagemesh.efficiency import format_efficiency, task_efficiency

    store = Store(tmp_path / "timing.db")
    store.migrate()
    store.upsert_task("task", source_id="T1")
    _timed_execution(store, "T1", start=10, finish=18, status="RUNNING")
    try:
        assert task_efficiency(store, "T1", since=10, until=20)["validation_seconds"] is None
        report = efficiency_report(store, ["T1"], since=10, until=20)
        assert report["totals"]["validation_seconds"] is None
        assert "validation time unknown" in "\n".join(format_efficiency(report))
    finally:
        store.close()


@pytest.mark.parametrize("count", [0, 1, 2, 3, 19, 20])
def test_execution_elapsed_quantiles_use_raw_global_samples(tmp_path, count):
    store = Store(tmp_path / "timing.db")
    store.migrate()
    for task in ("T1", "T2"):
        store.upsert_task(task, source_id=task)
    for index in range(count):
        # Deliberately unequal task populations: averaging task medians is wrong.
        _timed_execution(store, "T1" if index == 0 else "T2", start=10, finish=10 + index, kind="REVIEW")
    try:
        report = efficiency_report(store, ["T1", "T2", "T2"], since=10, until=40)
        summary = report["totals"]["execution_elapsed"]
        assert summary["sample_count"] == summary["selected_count"] == count
        assert summary["missing_count"] == 0
        assert summary["sum_seconds"] == (sum(range(count)) if count else None)
        assert summary["p50_seconds"] == ((count - 1) / 2 if count >= 2 else None)
        assert summary["p95_seconds"] == (18 if count == 20 else None)
        assert summary["minimum_samples"] == {"p50": 2, "p95": 20}
        assert summary["p95_method"] == "nearest_rank"
        assert len(report["tasks"]) == min(count, 2)
        if count:
            assert summary["by_kind"][0]["p50_seconds"] == summary["p50_seconds"]
        assert report["totals"]["provider_attempts"] == 0
        assert report["totals"]["invocation_elapsed"]["sample_count"] == 0
    finally:
        store.close()


def test_execution_elapsed_marks_invalid_and_incomplete_records_without_disclosing_them(tmp_path):
    store = Store(tmp_path / "timing.db")
    store.migrate()
    store.upsert_task("task", source_id="T1")
    rows = [
        (10, 10, "VALIDATION", "SUCCEEDED"),  # zero is a measured sample
        (10, 12, "IMPLEMENTATION", "FAILED"),
        (19, 20, "INTEGRATION", "SUCCEEDED"),
        (9, 12, "REVIEW", "SUCCEEDED"),  # outside cohort
        (21, 22, "REVIEW", "SUCCEEDED"),
        (11, 12, "REVIEW", "RUNNING"),
        (11, 12, "REVIEW", "UNKNOWN"),
        (11, 12, "REVIEW", "private status"),
        (11, 12, "private kind", "SUCCEEDED"),
        (11, "private finish", "REVIEW", "SUCCEEDED"),
        (11, float("inf"), "REVIEW", "SUCCEEDED"),
        (11, 10, "REVIEW", "SUCCEEDED"),
        (11, 21, "REVIEW", "SUCCEEDED"),
        ("private start", 12, "REVIEW", "SUCCEEDED"),
        (float("inf"), 12, "REVIEW", "SUCCEEDED"),
        (-float("inf"), 12, "REVIEW", "SUCCEEDED"),
    ]
    for start, finish, kind, status in rows:
        _timed_execution(store, "T1", start=start, finish=finish, kind=kind, status=status)
    try:
        result = efficiency_report(store, ["T1"], since=10, until=20)
        summary = result["totals"]["execution_elapsed"]
        assert summary["selected_count"] == 11
        assert summary["sample_count"] == 3 and summary["missing_count"] == 8
        assert summary["unassignable_start_count"] == 3
        assert summary["sum_seconds"] == 3
        assert summary["missing_reasons"] == {
            "running": 1, "unknown_status": 2, "unknown_kind": 1, "invalid_finish": 2,
            "inverted_timestamps": 1, "unfinished_at_cutoff": 1,
        }
        assert {group["kind"] for group in summary["by_kind"]} == {
            "IMPLEMENTATION", "VALIDATION", "REVIEW", "INTEGRATION", "UNKNOWN",
        }
        assert "private" not in json.dumps(result)
        assert result["totals"]["validation_seconds"] == 0
        from stagemesh.efficiency import format_efficiency
        rendered = "\n".join(format_efficiency(result))
        assert "recorded execution lifecycle elapsed" in rendered
        assert "execution-start cohort" in rendered and "recovery terminalization" in rendered
        assert "not overall wall time or provider process runtime" in rendered
        assert "3 start(s) unassignable" in rendered
        assert "validation time 0.0s (observed sum)" in rendered
    finally:
        store.close()


def test_execution_elapsed_overflow_remains_unknown(tmp_path):
    store = Store(tmp_path / "timing.db")
    store.migrate()
    store.upsert_task("task", source_id="T1")
    for _ in range(20):
        _timed_execution(store, "T1", start=0, finish=1e308)
    _timed_execution(store, "T1", start=-1e308, finish=1e308)
    try:
        report = efficiency_report(store, ["T1"], since=-1e308)
        summary = report["totals"]["execution_elapsed"]
        assert summary["sample_count"] == 20 and summary["missing_count"] == 1
        assert summary["missing_reasons"] == {"unrepresentable_duration": 1}
        assert summary["sum_seconds"] is None
        assert summary["p50_seconds"] == summary["p95_seconds"] == 1e308
        assert report["totals"]["validation_seconds"] is None
    finally:
        store.close()


def test_execution_elapsed_is_read_only_deduplicated_and_survives_reopen(tmp_path):
    database = tmp_path / "timing.db"
    store = Store(database)
    store.migrate()
    for task in ("T1", "T2", "outside"):
        store.upsert_task(task, source_id=task)
    for task, start, finish in [("T1", 10, 20), ("T2", 15, 20), ("outside", 10, 20)]:
        _timed_execution(store, task, start=start, finish=finish)
    before = list(store.conn.iterdump())
    expected = efficiency_report(store, ["T1", "T2"], since=10, until=20)
    assert list(store.conn.iterdump()) == before
    store.close()
    store = Store(database)
    try:
        report = efficiency_report(store, ["T1", "T2", "T1"], since=10, until=20)
        assert report == expected
        assert report["totals"]["execution_elapsed"]["sum_seconds"] == 15
        assert report["totals"]["execution_elapsed"]["p50_seconds"] == 7.5
        assert report["tasks"][0]["execution_elapsed"]["sum_seconds"] == 10
        assert report["tasks"][1]["execution_elapsed"]["sum_seconds"] == 5
        assert "concurrent intervals overlap" in report["totals"]["execution_elapsed"]["note"]
        assert efficiency_report(store, ["missing"])["totals"]["execution_elapsed"]["sample_count"] == 0
    finally:
        store.close()
    other = Store(tmp_path / "other.db")
    other.migrate()
    try:
        assert efficiency_report(other)["totals"]["execution_elapsed"]["sample_count"] == 0
    finally:
        other.close()


def test_planning_purposes_survive_recording_reopen_and_budgets(tmp_path):
    from stagemesh.efficiency import format_efficiency

    roles = ["planning_planner", "planning_planner_revision", "planning_challenger", "planning_challenger_migration"]
    database = tmp_path / "roles.db"
    store = Store(database)
    store.migrate()
    store.upsert_task("task", source_id="T1")
    for role in roles:
        record_provider_call(store, task_id="T1", purpose=role, provider="fixture", outcome="succeeded",
                             duration_seconds=2, usage=Usage(input=3, output=1))
    assert [call["purpose"] for call in provider_calls(store, "T1")] == roles
    store.close()
    store = Store(database)
    try:
        before = list(store.conn.iterdump())
        report = efficiency_report(store)
        assert {row["role"] for row in report["by_role"]} == set(roles)
        assert report["tasks"][0]["attempts_by_purpose"] == dict.fromkeys(roles, 1)
        assert report["totals"]["provider_attempts"] == 4 and report["totals"]["usage"]["input"] == 12
        assert report["totals"]["invocation_elapsed"]["sum_seconds"] == 8
        rendered = "\n".join(format_efficiency(report))
        assert all(role in rendered for role in roles)
        assert "historical receipts" in rendered
        assert check_task_budget(store, "T1", BudgetPolicy(max_provider_calls_per_task=4)).exceeded == "provider_calls"
        assert list(store.conn.iterdump()) == before
    finally:
        store.close()


def test_unknown_provider_purposes_never_become_implementation_or_escape_reports(tmp_path):
    from stagemesh.efficiency import format_efficiency

    store = Store(tmp_path / "roles.db")
    store.migrate()
    store.upsert_task("task", source_id="T1")
    record_provider_call(store, task_id="T1", purpose="private new purpose", provider="fixture", outcome="succeeded", duration_seconds=1)
    for role in ["private historical purpose", None, {"private": "purpose"}, "implementation"]:
        store.add_audit_event(PROVIDER_CALL, {"task_id": "T1", "purpose": role, "outcome": "succeeded"})
    try:
        before = list(store.conn.iterdump())
        calls = provider_calls(store, "T1")
        assert [call["purpose"] for call in calls] == ["unknown"] * 4 + ["implementation"]
        report = efficiency_report(store)
        assert report["tasks"][0]["attempts_by_purpose"] == {"unknown": 4, "implementation": 1}
        assert report["totals"]["provider_attempts"] == 5
        assert "private" not in json.dumps(report) + "\n".join(format_efficiency(report))
        assert "historical receipts" in report["purpose_note"]
        assert list(store.conn.iterdump()) == before
    finally:
        store.close()


def _golden_merge_project(project: Path, count: int):
    from autonomy_support import add_passing_evidence, contract_binding_args
    from test_exact_delivery import ExactTransport
    from test_run_ready import _register_workload_task
    from test_workload_preflight import EXPECTED, _capability, _source_state

    from stagemesh import exact_delivery
    from stagemesh.delivery_state import record_publication
    from stagemesh.domain import Stage
    from stagemesh.git import GitWorkspace
    from stagemesh.github import GitHubClient
    from stagemesh.task_sources import GitHubOutboundSync
    from stagemesh.workload_preflight import (
        DEFAULT_SNAPSHOT,
        freeze_workload_selection,
        preflight_workload,
        source_authority_digest,
        source_body_digest,
        workload_identity,
    )

    class NumberedTransport(ExactTransport):
        def __init__(self, candidate, number):
            super().__init__(candidate)
            self.number = number

        def request(self, method, path, body=None):
            expected_path = f"/repos/o/r/pulls/{self.number}"
            if path != expected_path:
                return super().request(method, path, body)
            status, headers, payload = super().request(method, "/repos/o/r/pulls/236", body)
            return status, headers, {**payload, "number": self.number}

    git = GitWorkspace(project)
    git.init_if_needed()
    manifests = project / "manifests"
    manifests.mkdir()
    files = [[{"path": f"case_{index}.test.js", "operation": "create"}] for index in range(count)]
    for index, scope in enumerate(files):
        (manifests / f"{index}.json").write_text(json.dumps({
            "scope": "direct", "files": scope, "children": [],
        }), encoding="utf-8")
    git.run("add", "--", "manifests")
    git.run("commit", "-m", "Golden reporting fixture base")
    base = git.run("rev-parse", "HEAD").stdout.strip()
    state = project / ".stagemesh"
    contracts = state / "contracts"
    contracts.mkdir(parents=True)
    (state / "config.json").write_text(json.dumps({
        "providers": {"fixture": "unused", "other": "unused"},
        "github": {"owner": "o", "repo": "r"}, "merging": {"required_checks": ["check"], "check_app_id": 42},
    }), encoding="utf-8")
    store = Store(cli_module.db_path(project))
    store.migrate()
    changes = []
    for index, scope in enumerate(files):
        task, implement, spec = f"task-{index}", str(1000 + index), str(2000 + index)
        _register_workload_task(store, task, implement)
        impl_source = _source_state(
            f"Governing specification issue: #{spec}\nApproved specification commit: {base}", authority="READY",
        )
        spec_source = _source_state(
            f"Specification for implementation: #{implement}\nApproved exact revision: {base}", authority="ACCEPTED",
        )
        sources = {}
        for role, number, source in (("implementation_source", implement, impl_source), ("specification_source", spec, spec_source)):
            store.cache_source("github", number, source, "fresh")
            sources[role] = {
                "id": number, "revision": source["revision"], "body_digest": source_body_digest(str(source["objective"])),
                "digest": source_authority_digest(source),
            }
        contract = {
            "objective": task, "explicit": True, "allowed_files": [scope[0]["path"]],
            "required_tests": [{"name": "aggregate", "command": ["python", "-c", "pass"]}],
        }
        (contracts / f"{task}.json").write_text(json.dumps(contract), encoding="utf-8")
        changes.append({
            "id": f"change-{index}", "kind": "direct", "task_id": task, **sources,
            "spec_pin": base, "manifest_revision": base, "manifest_path": f"manifests/{index}.json",
            "authority": "READY", "hold_reason": None, "dependencies": [], "scenarios": 1,
            "task_type": "typescript-node", "capability": _capability("typescript-node", scope, base),
        })
    (project / DEFAULT_SNAPSHOT).write_text(json.dumps({
        "schema_version": 1, "base_revision": base, "changes": changes, "children": [],
        "expected": dict.fromkeys(EXPECTED, 0) | {"active_changes": count, "direct": count, "scenarios": count, "task_types": 1},
    }), encoding="utf-8")
    report = preflight_workload(project, store)
    assert report["ok"], report["errors"]
    start = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    end = datetime(2026, 2, 1, tzinfo=UTC).timestamp()
    for index, scope in enumerate(files):
        task = f"task-{index}"
        freeze_workload_selection(project, store, task, workload_identity(report, task))
        name = scope[0]["path"]
        (project / name).write_text("// synthetic exact candidate\n", encoding="utf-8")
        git.run("add", "--", name)
        git.run("commit", "-m", f"Golden reporting candidate {index}")
        candidate = git.run("rev-parse", "HEAD").stdout.strip()
        git.run("checkout", "--detach", base)
        contract = json.loads((contracts / f"{task}.json").read_text(encoding="utf-8"))
        version, contract_hash, canonical = contract_binding_args(contract)
        store.set_task_baseline(task, base)
        store.add_candidate(task, candidate, "synthetic", durable_handoff=True)
        store.bind_contract(task, candidate, base, version, contract_hash, canonical)
        add_passing_evidence(store, task, candidate, baseline=base, contract=contract)
        binding = {"contract_version": version, "contract_hash": contract_hash, "baseline_sha": base, "candidate_sha": candidate}
        store.add_evidence(task, candidate, EvidenceKind.INTEGRATION, EvidenceStatus.PASSED, binding)
        store.advance_task(task, Stage.DONE)
        policy = exact_delivery.prepare_publication(store, task, candidate, "main")
        number = 300 + index
        record_publication(store, task, f"https://github.com/o/r/pull/{number}", candidate, "main", delivery_policy=policy)
        hosting = GitHubClient("o", "r", NumberedTransport(candidate, number))
        assert GitHubOutboundSync(store, hosting).reconcile_merged(task)
        with store.conn:
            store.conn.execute(
                "UPDATE audit_events SET created_at=? WHERE event_type='delivery.pr_merged_observed' "
                "AND json_extract(payload, '$.task_id')=?", (end if index == count - 1 else start + index, task),
            )
    return store, start, end


def test_golden_efficiency_allocation_uses_current_exact_merges(tmp_path, monkeypatch, capsys):
    from stagemesh.domain import Stage
    from stagemesh.efficiency import format_efficiency
    from stagemesh import workload_preflight
    from stagemesh.git import GitWorkspace
    from stagemesh.workload_preflight import DEFAULT_SNAPSHOT

    # Reuse decoded manifests from the same immutable Git pins in this disposable repository.
    monkeypatch.setattr(workload_preflight, "read_scope_manifest", lru_cache(maxsize=16)(workload_preflight.read_scope_manifest))
    project = tmp_path / "project"
    project.mkdir()
    store, _start, end = _golden_merge_project(project, 10)
    providers = {"fixture", "other"}
    path = tmp_path / "observation.json"
    try:
        store.upsert_task("done only", source_id="done")
        store.advance_task("done", Stage.DONE)
        store.upsert_task("provider success only", source_id="provider-only")
        for task, provider, usage in [
            ("task-0", "fixture", Usage(input=4, model="model-a", cost_amount="0.01", cost_currency="USD")),
            ("task-1", "other", Usage(output=3, model="model-b", cost_amount="0.02", cost_currency="EUR")),
            ("provider-only", "fixture", None),
        ]:
            record_provider_call(store, task_id=task, purpose="implementation", provider=provider, outcome="succeeded", duration_seconds=1, usage=usage)
        original = _observation()
        for receipt in [
            original,
            _observation(2, provider="other", value={**original["value"], "amount": "1", "currency": "EUR"}),
            _observation(3, value={**original["value"], "period_start": "2026-02-01", "period_end": "2026-03-01"}),
            _observation(4, value={**original["value"], "period_start": "2026-03-01", "period_end": "2026-04-01"}),
            _observation(5, value={**original["value"], "period_start": "2099-01-01", "period_end": "2100-01-01"}),
            _billing_observation(6, "api_billed_amount"),
            _billing_observation(7, "purchased_credit_usage"),
        ]:
            path.write_text(json.dumps(receipt), encoding="utf-8")
            assert import_operator_observation(store, path, providers) == "IMPORTED"
    finally:
        store.close()
    store = Store(cli_module.db_path(project))
    try:
        before = list(store.conn.iterdump())
        args = {"observation_providers": providers}
        assert cli_module.main(["--project", str(project), "efficiency", "--json", "--allocate-subscriptions"]) == 0
        report = json.loads(capsys.readouterr().out)
        coverage = report["current_merge_verification"]
        assert coverage["verified_task_share"] == {"numerator": 10, "denominator": 12}
        assert coverage["verified_task_count"] == coverage["unique_pr_count"] == 10
        assert coverage["by_recorded_implementation_transport"] == [{"transport": None, "verified_task_count": 10}]
        assert coverage["unverifiable_task_count"] == 2
        assert coverage["no_observation_task_count"] == 0
        assert report["totals"]["usage"]["calls_unknown"] == 1
        assert report["totals"]["usage"]["costs"] == [
            {"amount": "0.02", "currency": "EUR"}, {"amount": "0.01", "currency": "USD"},
        ]
        assert {row["model"] for row in report["by_model"]} == {"model-a", "model-b", "unknown"}
        allocation = report["subscription_allocation"]
        assert allocation["state"] == "CALCULATED_ESTIMATE"
        assert {(row["provider"], row["currency"], row["amount_numerator"], row["verified_task_divisor"])
                for row in allocation["entries"]} == {("fixture", "USD", "12.34", 9), ("fixture", "USD", "12.34", 1), ("other", "EUR", "1", 9)}
        assert "12.34 USD / 9 verified task(s)" in "\n".join(format_efficiency(report))
        assert "subscription_allocation" not in efficiency_report(store, ["task-0", "task-0"], **args)
        subset = efficiency_report(store, ["task-0", "task-0"], allocate_subscriptions=True, **args)
        assert subset["current_merge_verification"]["verified_task_share"] == {"numerator": 1, "denominator": 1}
        assert subset["subscription_allocation"]["entries"] == []
        partial = efficiency_report(store, since=end - 1, until=end, allocate_subscriptions=True, **args)
        assert partial["subscription_allocation"]["entries"] == []
        assert list(store.conn.iterdump()) == before

        from stagemesh import efficiency
        read = efficiency._operator_observation_report

        def mutate_during_read(*args):
            concurrent = Store(cli_module.db_path(project))
            try:
                concurrent.upsert_task("concurrent change", source_id="concurrent")
            finally:
                concurrent.close()
            return read(*args)

        with monkeypatch.context() as patch:
            patch.setattr(efficiency, "_operator_observation_report", mutate_during_read)
            raced = efficiency_report(store, since=end, allocate_subscriptions=True, **args)
        assert raced["subscription_allocation"]["entries"] == []
        config = project / ".stagemesh/config.json"
        original_config = config.read_bytes()

        def change_config_during_read(*args):
            config.write_bytes(original_config + b"\n")
            return read(*args)

        with monkeypatch.context() as patch:
            patch.setattr(efficiency, "_operator_observation_report", change_config_during_read)
            raced = efficiency_report(store, since=end, allocate_subscriptions=True, **args)
        assert raced["current_merge_verification"]["verified_task_count"] == 1
        assert raced["subscription_allocation"]["entries"] == []
        git = GitWorkspace(project)
        base = git.head()

        def change_head_during_read(*args):
            git.run("checkout", "--detach", str(store.latest_candidate("task-9")["sha"]))
            return read(*args)

        with monkeypatch.context() as patch:
            patch.setattr(efficiency, "_operator_observation_report", change_head_during_read)
            raced = efficiency_report(store, since=end, allocate_subscriptions=True, **args)
        assert raced["current_merge_verification"]["verified_task_count"] == 1
        assert raced["subscription_allocation"]["entries"] == []
        git.run("checkout", "--detach", base)
        changed_config = json.loads(original_config)
        del changed_config["providers"]["fixture"]
        config.write_text(json.dumps(changed_config), encoding="utf-8")
        stale_provider_set = efficiency_report(store, since=end, allocate_subscriptions=True, **args)
        assert stale_provider_set["current_merge_verification"]["verified_task_count"] == 1
        assert stale_provider_set["subscription_allocation"]["entries"] == []
        (project / DEFAULT_SNAPSHOT).unlink()
        drifted = efficiency_report(store, allocate_subscriptions=True, **args)
        assert drifted["current_merge_verification"]["verified_task_count"] == 0
        assert drifted["subscription_allocation"]["entries"] == []
    finally:
        store.close()
    other = Store(tmp_path / "empty.db")
    try:
        other.migrate()
        empty = efficiency_report(other, allocate_subscriptions=True, **args)
        assert empty["current_merge_verification"]["verified_task_share"] is None
        assert empty["subscription_allocation"]["entries"] == []
    finally:
        other.close()


def test_efficiency_keeps_provider_reported_model_and_role_together(tmp_path):
    from stagemesh.efficiency import format_efficiency

    path = tmp_path / "joint.db"
    store = Store(path)
    store.migrate()
    for task in ("T1", "T2"):
        store.upsert_task(task, source_id=task)
    calls = [
        ("T1", "alpha", "implementation", Usage(input=0, model="shared", cost_amount="0.10", cost_currency="USD")),
        ("T1", "alpha", "implementation", Usage(input=0, model="shared", cost_amount="0.10", cost_currency="EUR")),
        ("T1", "alpha", "review", Usage(output=3, model="shared")),
        ("T2", "beta", "review", Usage(input=4, model="shared")),
        ("T2", "beta", "review", Usage(input=2, model="vendor/model:2026.12+fast")),
        ("T2", "beta", "planning_planner", Usage(cached_input=2)),
        ("T2", "unknown", "planning_planner", Usage(model="unknown")),
    ]
    for task, provider, purpose, usage in calls:
        record_provider_call(store, task_id=task, provider=provider, purpose=purpose,
                             outcome="succeeded", duration_seconds=2, usage=usage)
    store.add_audit_event(PROVIDER_CALL, {
        "task_id": "T1", "provider": {"private": "history"}, "purpose": "malformed", "usage": ["private"],
    })
    store.add_audit_event(PROVIDER_CALL, {
        "task_id": "T2", "provider": "bad\u0085label", "purpose": "review",
        "usage": {"identity": {"model": "sk-" + "A" * 32}},
    })
    for provider, model, provenance in [
        ("my private task notes", "https://example.test/private", "PROVIDER_REPORTED"),
        ("C:/Users/synthetic/private-document", "C:/Users/synthetic/private-document", "PROVIDER_REPORTED"),
        ("account@example.test", "private note", "PROVIDER_REPORTED"),
        ("beta", "configured-not-reported", "OPERATOR_INPUT"),
    ]:
        store.add_audit_event(PROVIDER_CALL, {
            "task_id": "T2", "provider": provider, "purpose": "review",
            "usage": {"identity": {"model": model}, "provenance": {"model": provenance}},
        })
    for malformed_usage in ({"reported": "false", "input": 9}, {"reported": True, "input": False}):
        store.add_audit_event(PROVIDER_CALL, {"task_id": "T2", "purpose": "review", "usage": malformed_usage})
    with store.conn:
        store.conn.execute(
            "UPDATE audit_events SET created_at=10 WHERE event_type=?", (PROVIDER_CALL,),
        )
    record_provider_call(store, task_id="T2", provider="outside", purpose="review",
                         outcome="succeeded", duration_seconds=999, usage=Usage(model="outside"))
    store.close()

    store = Store(path)
    try:
        before = list(store.conn.iterdump())
        report = efficiency_report(store, ["T1", "T2", "T1"], since=10, until=10)
        rows = report["by_provider_model_role"]
        groups = {(item["provider"], item["model"], item["role"]): item for item in rows}
        assert set(groups) == {
            ("alpha", "shared", "implementation"), ("alpha", "shared", "review"),
            ("beta", "shared", "review"), ("beta", "vendor/model:2026.12+fast", "review"),
            ("beta", None, "planning_planner"), ("beta", None, "review"),
            ("unknown", "unknown", "planning_planner"), (None, None, "unknown"), (None, None, "review"),
        }
        assert sum(row["provider_attempts"] for row in rows) == report["totals"]["provider_attempts"] == 15
        assert report["totals"]["usage"]["calls_reporting"] == 6
        assert report["totals"]["usage"]["calls_unknown"] == 9
        assert report["totals"]["usage"]["input"] == 6
        assert sum(row["usage"]["calls_unknown"] for row in rows) == report["totals"]["usage"]["calls_unknown"]
        implementation = groups["alpha", "shared", "implementation"]
        assert implementation["usage"]["input"] == 0
        assert implementation["usage"]["output"] is None
        assert implementation["usage"]["costs"] == [
            {"currency": "EUR", "amount": "0.10"}, {"currency": "USD", "amount": "0.10"},
        ]
        assert implementation["invocation_elapsed"]["sum_seconds"] == 4
        per_task = {task["task_id"]: task["usage_by_provider_model_role"] for task in report["tasks"]}
        assert sum(row["provider_attempts"] for row in per_task["T1"]) == 4
        assert sum(row["provider_attempts"] for row in per_task["T2"]) == 11
        rendered = json.dumps(report)
        assert all(value not in rendered for value in ("private", "sk-", "example.test", "configured-not-reported"))
        assert any("alpha" in line and "shared" in line and "implementation" in line for line in format_efficiency(report))
        assert list(store.conn.iterdump()) == before
    finally:
        store.close()

    other = Store(tmp_path / "other.db")
    try:
        other.migrate()
        assert efficiency_report(other)["by_provider_model_role"] == []
    finally:
        other.close()


def test_efficiency_reports_typed_retry_request_cohorts(tmp_path):
    from stagemesh.domain import ExecutionKind, ExecutionStatus
    from stagemesh.efficiency import format_efficiency

    path = tmp_path / "retry-report.db"
    store = Store(path)
    store.migrate()
    for task in ("T1", "T2"):
        store.upsert_task(task, source_id=task)
    superseded = store.add_audit_event("task.remediation_queued", {"task_id": "T1"})
    completed = store.add_audit_event("task.operator_retry_requested", {"task_id": "T1"})
    first_claim = store.acquire_claim("T1", "worker")
    assert first_claim is not None
    store.release_claim(first_claim)
    claim = store.acquire_claim("T1", "worker")
    assert claim is not None
    execution = store.start_execution(task_id="T1", claim_id=claim, kind=ExecutionKind.VALIDATION)
    store.finish_execution(execution, ExecutionStatus.SUCCEEDED)
    store.release_claim(claim)

    legacy = store.add_audit_event("task.auto_retried_provider_failure", {"task_id": "T2"})
    damaged = store.add_audit_event("task.block_reentered", {"task_id": "T2"})
    mismatched = store.add_audit_event("task.operator_retry_requested", {"task_id": "T2"})
    unrelated = store.start_execution(task_id="T1", claim_id=None, kind=ExecutionKind.VALIDATION)
    with store.conn:
        for event, at in [(superseded, 10), (completed, 20), (legacy, 11), (damaged, 12), (mismatched, 13)]:
            store.conn.execute("UPDATE audit_events SET created_at=? WHERE id=?", (at, event))
            store.conn.execute("UPDATE retry_attempts SET created_at=? WHERE retry_event_id=?", (at, event))
        store.conn.execute("DELETE FROM retry_attempts WHERE retry_event_id=?", (legacy,))
        store.conn.execute("UPDATE retry_attempts SET kind='private',state='private' WHERE retry_event_id=?", (damaged,))
        store.conn.execute(
            "UPDATE retry_attempts SET execution_id=?,claim_id=?,state='FAILED' WHERE retry_event_id=?",
            (unrelated, first_claim, mismatched),
        )
    released = store.acquire_claim("T2", "worker")
    assert released is not None
    store.release_claim(released)
    invalid_queue = store.add_audit_event("task.remediation_queued", {"task_id": "T2"})
    ambiguous = store.add_audit_event("task.remediation_queued", {"task_id": "T2"})
    store.add_audit_event("task.remediation_queued", {"task_id": "T2"})
    with store.conn:
        store.conn.execute(
            "UPDATE audit_events SET payload=?,created_at=15 WHERE id=?",
            ('{"task_id":"T2","task_id":"T1"}', ambiguous),
        )
        store.conn.execute("UPDATE retry_attempts SET created_at=15 WHERE retry_event_id=?", (ambiguous,))
        store.conn.execute("UPDATE audit_events SET created_at=14 WHERE id=?", (invalid_queue,))
        store.conn.execute(
            "UPDATE retry_attempts SET state='QUEUED',claim_id=?,created_at=14 WHERE retry_event_id=?",
            (released, invalid_queue),
        )
    store.close()

    store = Store(path)
    try:
        before = list(store.conn.iterdump())
        report = efficiency_report(store, ["T1", "T2", "T2"], since=10, until=20)
        retry = report["totals"]["recorded_retry_requests"]
        assert retry["request_count"] == 6 and retry["execution_bound_count"] == 1
        assert retry["window_basis"] == "retry_request_recorded_at"
        assert retry["state_basis"] == "current_retry_ledger"
        states = {(g["kind"], g["state"]): (g["request_count"], g["execution_bound_count"]) for g in retry["groups"]}
        assert states == {
            ("automatic_provider", "NO_TYPED_ROW"): (1, 0), ("blocked_reentry", "UNVERIFIABLE"): (1, 0),
            ("operator", "SUCCEEDED"): (1, 1), ("operator", "UNVERIFIABLE"): (1, 0),
            ("remediation", "SUPERSEDED"): (1, 0), ("remediation", "UNVERIFIABLE"): (1, 0),
        }
        tasks = {row["task_id"]: row["recorded_retry_requests"]["request_count"] for row in report["tasks"]}
        assert tasks == {"T1": 2, "T2": 4}
        assert report["totals"]["provider_attempts"] == 0
        assert report["totals"]["usage"]["calls_reporting"] == 0
        assert "private" not in json.dumps(report)
        assert "6 recorded retry request(s)" in "\n".join(format_efficiency(report))
        assert list(store.conn.iterdump()) == before
    finally:
        store.close()

    other = Store(tmp_path / "other.db")
    try:
        other.migrate()
        assert efficiency_report(other)["totals"]["recorded_retry_requests"]["request_count"] == 0
    finally:
        other.close()


@pytest.mark.parametrize(("severity", "passed", "findings"), [(None, 1, 0), ("nit", 1, 0), ("high", 0, 1)])
def test_efficiency_counts_first_complete_review_pair_per_pinned_scope(role_rig, severity, passed, findings, tmp_path):
    from test_review_terminalization import TASK

    from stagemesh.domain import ExecutionKind, ExecutionStatus
    from stagemesh.efficiency import format_efficiency

    project, store, candidate, _policy, pool, reviewer, _bound = role_rig
    # Earlier single-review evidence has no normal/adverse counterpart.
    store.add_evidence(TASK, candidate, EvidenceKind.REVIEW, EvidenceStatus.PASSED, {
        "review_execution_invoked": True, "independent_reviewer": True,
        "review_verdict": "PASS",
    })
    assert reviewer.review(store, TASK, candidate, project) == EvidenceStatus.PASSED
    partial = efficiency_report(store, [TASK])["totals"]["recorded_review_pairs"]
    assert partial["completed_pair_count"] == 0
    if severity is not None:
        pool.adapters["grok"].response = json.dumps({
            "decision": "FAIL_WITH_FINDINGS", "findings": [{"severity": severity, "message": "private fixture finding"}],
        })
    expected = EvidenceStatus.PASSED if passed else EvidenceStatus.FAILED
    assert reviewer.review(store, TASK, candidate, project) == expected
    evidence = store.conn.execute(
        "SELECT id,status,payload FROM evidence WHERE kind='REVIEW' ORDER BY rowid",
    ).fetchall()
    normal, adverse = evidence[-2:]
    with store.conn:
        store.conn.execute("UPDATE evidence SET created_at=10 WHERE id=?", (normal["id"],))
        store.conn.execute("UPDATE evidence SET created_at=20 WHERE id=?", (adverse["id"],))
    copy = store.add_evidence(TASK, candidate, EvidenceKind.REVIEW, expected, json.loads(adverse["payload"]))
    with store.conn:
        store.conn.execute("UPDATE evidence SET created_at=30 WHERE id=?", (copy,))

    reopened = Store(store.db_path)
    try:
        before = list(reopened.conn.iterdump())
        report = efficiency_report(reopened, [TASK, TASK], since=20, until=20)
        result = report["totals"]["recorded_review_pairs"]
        assert result["completed_pair_count"] == 1
        assert result["passed_pair_count"] == passed
        assert result["findings_pair_count"] == findings
        assert result["window_basis"] == "first_complete_pair_recorded_at"
        assert report["tasks"][0]["recorded_review_pairs"] == result
        assert efficiency_report(reopened, [TASK], since=21, until=30)["totals"]["recorded_review_pairs"]["completed_pair_count"] == 0
        assert "private fixture finding" not in json.dumps(result)
        assert "1 recorded complete review pair(s)" in "\n".join(format_efficiency(report))
        assert list(reopened.conn.iterdump()) == before

        reused_ids = []
        policy_copy = "e" * 64
        for at, row in ((25, normal), (26, adverse)):
            updated = json.loads(row["payload"])
            updated["adverse_policy_digest"] = policy_copy
            for role in updated["review_roles"].values():
                role["policy_digest"] = policy_copy
            reused = reopened.add_evidence(TASK, candidate, EvidenceKind.REVIEW, EvidenceStatus(row["status"]), updated)
            reused_ids.append(reused)
            with reopened.conn:
                reopened.conn.execute("UPDATE evidence SET created_at=? WHERE id=?", (at, reused))
        original_policy_only = efficiency_report(reopened, [TASK], since=20, until=30)["totals"]["recorded_review_pairs"]
        assert original_policy_only["completed_pair_count"] == 1
        with reopened.conn:
            reopened.conn.executemany("DELETE FROM evidence WHERE id=?", [(item,) for item in reused_ids])

        unrelated_sha = "e" * 40
        unrelated = reopened.start_execution(
            task_id=TASK, claim_id=None, kind=ExecutionKind.IMPLEMENTATION, candidate_sha=unrelated_sha, actor="codex",
        )
        reopened.finish_execution(unrelated, ExecutionStatus.SUCCEEDED)
        all_ids = (normal["id"], adverse["id"], copy)
        with reopened.conn:
            reopened.conn.execute("UPDATE evidence SET created_at=? WHERE id=?", (float("inf"), adverse["id"]))
        unassignable = efficiency_report(reopened, [TASK], since=20)["totals"]["recorded_review_pairs"]
        assert unassignable["completed_pair_count"] == 0
        with reopened.conn:
            reopened.conn.execute("UPDATE evidence SET created_at=20 WHERE id=?", (adverse["id"],))
            reopened.conn.execute(
                "UPDATE evidence SET payload=json_set(payload,'$.implementer_execution_id',?,"
                "'$.implementer_origin_candidate',?) WHERE id IN (?,?,?)",
                (unrelated, unrelated_sha, *all_ids),
            )
        spoofed = efficiency_report(reopened, [TASK], since=20)["totals"]["recorded_review_pairs"]
        assert spoofed["completed_pair_count"] == 0
        with reopened.conn:
            for row in (normal, adverse):
                updated = json.loads(row["payload"])
                updated["baseline_sha"] = "f" * 40
                targets = (row["id"], copy) if row["id"] == adverse["id"] else (row["id"], row["id"])
                reopened.conn.execute("UPDATE evidence SET payload=? WHERE id IN (?,?)", (json.dumps(updated), *targets))
        wrong_baseline = efficiency_report(reopened, [TASK], since=20)["totals"]["recorded_review_pairs"]
        assert wrong_baseline["completed_pair_count"] == 0
        with reopened.conn:
            for row in (normal, adverse):
                reopened.conn.execute("UPDATE evidence SET payload=? WHERE id=?", (row["payload"], row["id"]))
            reopened.conn.execute("DELETE FROM evidence WHERE id=?", (normal["id"],))
        damaged = efficiency_report(reopened, [TASK], since=20)["totals"]["recorded_review_pairs"]
        assert damaged["completed_pair_count"] == 0
    finally:
        reopened.close()

    other = Store(tmp_path / "other-review-store.db")
    try:
        other.migrate()
        assert efficiency_report(other)["totals"]["recorded_review_pairs"]["completed_pair_count"] == 0
    finally:
        other.close()


def test_efficiency_measures_only_unique_completed_provider_wait_receipts(tmp_path, monkeypatch):
    from stagemesh import efficiency
    from stagemesh.efficiency import format_efficiency

    path = tmp_path / "wait-receipts.db"
    store = Store(path)
    store.migrate()
    for task in ("T1", "T2"):
        store.upsert_task(task, source_id=task)

    def wait(task, stage, start_at, finishes, deadline=True):
        payload = {"task_id": task, "stage": stage}
        if deadline:
            payload["retry_at"] = start_at + 600
        start = store.add_audit_event("queue.provider_wait", payload)
        rows = [(start_at, start)]
        for at, elapsed, finish_stage in finishes:
            end = store.add_audit_event("queue.provider_wait_finished", {
                "task_id": task, "stage": finish_stage, "wait_event_id": start, "duration_seconds": elapsed,
            })
            rows.append((at, end))
        with store.conn:
            store.conn.executemany("UPDATE audit_events SET created_at=? WHERE id=?", rows)
        return start

    wait("T1", "IMPLEMENT", 10, [(11, 0, "IMPLEMENT")])
    wait("T1", "REVIEW", 10, [(20, 3.5, "REVIEW")])
    late_wait = wait("T1", "IMPLEMENT", 12, [])
    wait("T1", "REVIEW", 12, [(14, 30, "REVIEW"), (15, 40, "REVIEW")])
    wait("T2", "IMPLEMENT", 12, [(15, 2, "REVIEW")])
    wait("T2", "IMPLEMENT", 12, [(14, -1, "IMPLEMENT")])
    wait("T2", "REVIEW", 12, [(21, 4, "REVIEW")])
    wait("T2", "REVIEW", 9, [(11, 100, "REVIEW")])
    wait("T2", "private", 12, [(13, 6, "private")])
    wait("T2", "IMPLEMENT", 12, [(13, 6, "IMPLEMENT")], deadline=False)
    store.close()

    store = Store(path)
    try:
        before = list(store.conn.iterdump())
        report = efficiency_report(store, ["T1", "T2", "T1"], since=10, until=20)
        waits = report["totals"]["provider_wait_elapsed"]
        assert waits["selected_count"] == 7
        assert waits["sample_count"] == 2 and waits["missing_count"] == 5
        assert waits["sum_seconds"] == 3.5 and waits["p50_seconds"] == 1.75
        for info in (waits, *waits["by_stage"]):
            assert info["window_basis"] == "provider_wait_started_at"
            assert info["source"] == "recorded_monotonic_provider_wait"
            assert "unknown duration" in info["note"]
        assert {row["stage"]: row["sum_seconds"] for row in waits["by_stage"]} == {"IMPLEMENT": 0, "REVIEW": 3.5}
        by_task = {row["task_id"]: row["provider_wait_elapsed"] for row in report["tasks"]}
        assert by_task["T1"]["sample_count"] == 2
        assert by_task["T2"]["sum_seconds"] is None and by_task["T2"]["missing_count"] == 3
        assert "private" not in json.dumps(waits)
        assert "observed provider retry wait" in "\n".join(format_efficiency(report))
        assert list(store.conn.iterdump()) == before

        read_waits = efficiency._task_provider_waits
        queried = []

        def add_finish_after_first_read(store, task, since, until):
            measured = read_waits(store, task, since, until)
            queried.append(task)
            if task == "T1" and queried.count(task) == 1:
                writer = Store(path)
                try:
                    end = writer.add_audit_event("queue.provider_wait_finished", {
                        "task_id": task, "stage": "IMPLEMENT", "wait_event_id": late_wait, "duration_seconds": 8,
                    })
                    with writer.conn:
                        writer.conn.execute("UPDATE audit_events SET created_at=19 WHERE id=?", (end,))
                finally:
                    writer.close()
            return measured

        with monkeypatch.context() as patch:
            patch.setattr(efficiency, "_task_provider_waits", add_finish_after_first_read)
            first = efficiency_report(store, ["T1", "T2"], since=10, until=20)
        assert queried == ["T1", "T2"]
        assert first["totals"]["provider_wait_elapsed"]["sample_count"] == 2
        assert sum(row["provider_wait_elapsed"]["sample_count"] for row in first["tasks"]) == 2
        refreshed = efficiency_report(store, ["T1", "T2"], since=10, until=20)["totals"]["provider_wait_elapsed"]
        assert refreshed["sample_count"] == 3 and refreshed["p50_seconds"] == 3.5

    finally:
        store.close()


def test_efficiency_measures_clipped_completed_blocked_time_from_durable_history(tmp_path, monkeypatch):
    from stagemesh import persistence
    from stagemesh.efficiency import format_efficiency

    path = tmp_path / "blocked.db"
    store = Store(path)
    store.migrate()

    def at(when, method, *args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(persistence.time, "time", lambda: when)
            return method(*args, **kwargs)

    crossing = at(1, store.upsert_task, "crossing")
    for start, end in [(30, 90), (120, 180)]:
        at(start, store.block_task, crossing)
        assert at(end, store.unblock_task, crossing)
    open_task = at(2, store.upsert_task, "still open")
    at(140, store.block_task, open_task)
    future = at(3, store.upsert_task, "future")
    at(150, store.block_task, future)
    zero = at(4, store.upsert_task, "zero duration")
    at(65, store.block_task, zero)
    assert at(65, store.unblock_task, zero)
    missing = at(5, store.upsert_task, "legacy")
    at(60, store.block_task, missing)
    with store.conn:
        store.conn.execute("DELETE FROM audit_events WHERE event_type='task.created' AND json_extract(payload, '$.task_id')=?", (missing,))
    store.close()

    store = Store(path)
    try:
        before = list(store.conn.iterdump())
        ids = [crossing, open_task, future, zero, missing, crossing]
        report = efficiency_report(store, ids, since=60, until=150)
        totals = report["totals"]["recorded_blocked_time"]
        assert totals == {
            "observed_minutes": 1.0, "completed_interval_count": 3, "open_interval_count": 1,
            "unavailable_task_count": 1, "window_basis": "completed_blocked_interval_overlap",
        }
        by_task = {row["task_id"]: row["recorded_blocked_time"] for row in report["tasks"]}
        assert by_task[crossing]["observed_minutes"] == 1.0
        assert by_task[zero]["observed_minutes"] == 0.0
        assert by_task[open_task]["observed_minutes"] is None
        assert by_task[missing]["unavailable_task_count"] == 1
        assert future not in by_task
        assert task_efficiency(store, missing)["recorded_blocked_time"]["unavailable_task_count"] == 1
        assert task_efficiency(store, open_task, since=150)["recorded_blocked_time"]["open_interval_count"] == 1
        assert task_efficiency(store, open_task, since=150, until=150)["recorded_blocked_time"]["open_interval_count"] == 0
        assert task_efficiency(store, crossing, since=90, until=120)["recorded_blocked_time"]["completed_interval_count"] == 0
        assert "recorded blocked time 1 min" in "\n".join(format_efficiency(report))
        assert list(store.conn.iterdump()) == before
    finally:
        store.close()

    other = Store(tmp_path / "other.db")
    try:
        other.migrate()
        assert efficiency_report(other)["totals"]["recorded_blocked_time"]["observed_minutes"] is None
    finally:
        other.close()


@pytest.mark.parametrize("damage", ["timestamp", "reverse", "duplicate", "malformed_status", "durable_status"])
def test_efficiency_does_not_measure_inconsistent_blocked_history(tmp_path, damage):
    store = Store(tmp_path / "damaged.db")
    store.migrate()
    task = store.upsert_task("damaged")
    store.block_task(task)
    assert store.unblock_task(task)
    try:
        with store.conn:
            if damage == "durable_status":
                store.conn.execute("UPDATE tasks SET status='BLOCKED' WHERE id=?", (task,))
            else:
                exit_row = store.conn.execute(
                    "SELECT id, payload FROM audit_events WHERE event_type='task.status_changed' ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                if damage in {"timestamp", "reverse"}:
                    value = "invalid" if damage == "timestamp" else 1
                    store.conn.execute("UPDATE audit_events SET created_at=? WHERE id=?", (value, exit_row["id"]))
                else:
                    payload = json.loads(exit_row["payload"])
                    if damage == "duplicate":
                        raw = '{"current_status":"BLOCKED",' + exit_row["payload"][1:]
                    else:
                        payload["current_status"] = ["OPEN"]
                        raw = json.dumps(payload)
                    store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (raw, exit_row["id"]))
        blocked = task_efficiency(store, task)["recorded_blocked_time"]
        assert blocked["observed_minutes"] is None
        assert blocked["completed_interval_count"] == 0
        assert blocked["unavailable_task_count"] == 1
    finally:
        store.close()


def test_recorded_implementation_transport_needs_matching_frozen_lineage(tmp_path):
    from stagemesh.domain import ExecutionKind, ExecutionStatus
    from stagemesh.efficiency import _merge_transport_counts, _recorded_implementation_transport
    from stagemesh.review_identity import command_snapshot, record_implementation_identity

    store = Store(tmp_path / "transport.db")
    store.migrate()

    def identity(task, sha, transport, actor, command):
        execution = store.start_execution(task_id=task, claim_id=None, kind=ExecutionKind.IMPLEMENTATION, actor=actor)
        store.finish_execution(execution, ExecutionStatus.SUCCEEDED, sha)
        record_implementation_identity(store, task, sha, execution, command_snapshot(transport, [command]))

    try:
        task = store.upsert_task("task")
        current, previous, unsafe = (digit * 40 for digit in "abc")
        for sha, transport in [(current, "unknown"), (previous, "unknown"), (unsafe, "https://private.example")]:
            store.add_candidate(task, sha, transport, durable_handoff=True)
        identity(task, previous, "unknown", "unknown", "previous-command")
        identity(task, current, "unknown", "different-actor", "wrong-actor-command")
        assert _recorded_implementation_transport(store, task, current) is None
        identity(task, current, "unknown", "unknown", "current-command")
        names = [_recorded_implementation_transport(store, task, current)]
        identity(task, unsafe, "https://private.example", "https://private.example", "private-command")
        names.append(_recorded_implementation_transport(store, task, unsafe))
        identity(task, current, "unknown", "unknown", "conflicting-command")
        names.append(_recorded_implementation_transport(store, task, current))
        assert _merge_transport_counts([{"recorded_implementation_transport": name} for name in names]) == [
            {"transport": "unknown", "verified_task_count": 1}, {"transport": None, "verified_task_count": 2},
        ]
    finally:
        store.close()
