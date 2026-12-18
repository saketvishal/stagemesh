"""Executable acceptance tests for StageMesh provider-independent and model-independent execution.

Covers Scenarios A through J through StageMesh's actual governed lifecycle:
- A: Multiple providers available -> prefers independent providers (Priority 1)
- B: Preferred provider unavailable -> selects another qualified independent provider
- C: Single provider with two verified distinct models -> completes planning & review under approved policy
- D: Single provider with one eligible model -> refuses to violate independence
- E: Selected model unavailable -> model-specific cooldown, selects approved alternative model
- F: Provider/account quota exhausted -> provider-wide cooldown, does not retry other models on same account
- G: Restart during fallback -> preserves task, candidate, receipts, spec bindings, and cooldown state
- H: Same model presented under different aliases -> refuses false independence
- I: Missing or unverified effective-model evidence -> refuses to manufacture independence
- J: Existing configurations without model routing -> existing supported behavior preserved
"""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from stagemesh.config import ConfigValidationError, load_config
from stagemesh.contract_binding import bind_task_contract, contract_for_candidate
from stagemesh.domain import EvidenceKind, EvidenceStatus, ExecutionStatus
from stagemesh.execution import MODEL_UNAVAILABLE, classify_failure
from stagemesh.persistence import Store
from stagemesh.planning_execution import (
    PlanningExecutionError,
    ensure_executed_planning,
    governed_planning_error,
    governed_planning_pool,
    planning_execution_receipts,
)
from stagemesh.provider_models import (
    canonical_model_id,
    discover_provider_models,
    extract_verified_effective_model,
    failure_scope,
    model_qualification_record,
    models_are_distinct,
)
from stagemesh.provider_pool import (
    IMPLEMENT,
    REVIEW,
    PooledExecutor,
    ProviderLog,
    ProviderPool,
    configured_stage_pools,
)
from stagemesh.providers import adapters_from_config
from stagemesh.review import Reviewer, independent_review_verified
from stagemesh.review_identity import implementation_identity
from stagemesh.spec_planning import freeze_planning_challenge, load_planning_challenge


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _init_repo(tmp_path: Path, config_data: dict[str, object]) -> tuple[Path, Store, str]:
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-b", "main")
    _git(project, "config", "user.name", "StageMesh Test")
    _git(project, "config", "user.email", "test@stagemesh.local")
    (project / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(project, "add", "app.py")
    _git(project, "commit", "-m", "initial")
    baseline = _git(project, "rev-parse", "HEAD")

    stagemesh_dir = project / ".stagemesh"
    stagemesh_dir.mkdir()
    (stagemesh_dir / "config.json").write_text(json.dumps(config_data, indent=2), encoding="utf-8")
    store = Store(stagemesh_dir / "stagemesh.sqlite3")
    store.migrate()
    return project, store, baseline


def _write_stub_script(tmp_path: Path, name: str, body: str) -> Path:
    script = tmp_path / f"{name}.py"
    script.write_text(body, encoding="utf-8")
    return script


def _make_dual_role_stub(tmp_path: Path, name: str, log_file: Path) -> Path:
    """Stub CLI that supports --model, implementation edits, review JSON, and planning/challenge JSON.

    Behavior is controlled per model via env/file-free model-name conventions:
    - model containing 'missing-model': exits 1 with 'Error: model_not_found'
    - model containing 'quota-exhausted': exits 1 with '429 quota exceeded'
    - model containing 'unverified': omits verified effective-model telemetry
    - model containing 'alias-target-a': emits effective model 'model-alpha'
    - otherwise: emits verified effective model equal to requested model
    """
    return _write_stub_script(
        tmp_path,
        name,
        f"""
import json, pathlib, sys

args = sys.argv[1:]
model = None
for i, token in enumerate(args):
    if token in ("--model", "-m") and i + 1 < len(args):
        model = args[i + 1]
    elif token.startswith("--model="):
        model = token.split("=", 1)[1]

prompt = sys.stdin.read() if not sys.stdin.isatty() else ""
log_path = pathlib.Path({str(log_file)!r})
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"stub": {name!r}, "model": model, "cwd": str(pathlib.Path.cwd())}}) + "\\n")

if model and "missing-model" in model:
    sys.stderr.write(f"Error: model_not_found: model {{model}} is not available for your account\\n")
    sys.exit(1)
if model and "quota-exhausted" in model:
    sys.stderr.write("Error 429: weekly limit / quota exceeded for account\\n")
    sys.exit(1)

effective = None if (model and "unverified" in model) else ("model-alpha" if (model and "alias-target-a" in model) else model)

def emit(text_body):
    if effective:
        print(json.dumps({{
            "type": "result",
            "result": text_body,
            "usage": {{"input_tokens": 10, "output_tokens": 5, "model": effective}},
            "provenance": "provider",
        }}))
    else:
        print(text_body)

if "planning_spec_hash" in prompt or "challenge" in prompt.lower() and "verdict" in prompt.lower() and "required_decisions" in prompt.lower():
    emit(json.dumps({{"verdict": "accept", "findings": [], "required_decisions": []}}))
    sys.exit(0)

if "affected_paths" in prompt and "non_goals" in prompt and "acceptance_checks" in prompt:
    emit(json.dumps({{
        "behavior": ["Update app value"],
        "non_goals": ["No unrelated files"],
        "affected_paths": ["app.py"],
        "spec_refs": [],
        "acceptance_checks": ["Check app.py"],
    }}))
    sys.exit(0)

if "decision" in prompt.lower() and "findings" in prompt.lower():
    emit(json.dumps({{"decision": "PASS", "findings": []}}))
    sys.exit(0)

# Implementation mode: modify provider-smoke.txt (smoke) or app.py in cwd
smoke_target = pathlib.Path.cwd() / "provider-smoke.txt"
if smoke_target.exists():
    smoke_target.write_text("after\\n", encoding="utf-8")
target = pathlib.Path.cwd() / "app.py"
if target.exists():
    target.write_text(f"VALUE = 2  # by {name}/{{model}}\\n", encoding="utf-8")
emit("implemented")
""",
    )


def _cmd(script: Path) -> str:
    return f"{Path(sys.executable).as_posix()} {script.as_posix()}"


def _create_task(store: Store, project: Path, task_id: str, baseline: str) -> tuple[str, str]:
    store.upsert_task("Update app.py VALUE to 2", source="local", source_id=task_id)
    store.set_task_baseline(task_id, baseline)
    contract_path = project / ".stagemesh" / "contracts" / f"{task_id}.json"
    contract_path.parent.mkdir(parents=True, exist_ok=True)
    contract_path.write_text(
        json.dumps(
            {
                "objective": "Update app.py VALUE to 2",
                "allowed_paths": ["app.py"],
                "required_tests": [],
                "acceptance_criteria": ["VALUE is updated"],
            }
        ),
        encoding="utf-8",
    )
    bound = bind_task_contract(store, project, task_id, baseline_sha=baseline)
    return bound.digest, bound.canonical_json


def _read_calls(log_file: Path) -> list[dict[str, object]]:
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- Unit & Qualification Checks ---

def test_model_qualification_distinguishes_all_states_and_failure_scopes() -> None:
    is_cap, reason = classify_failure(1, "", "Error: model_not_found: model foo does not exist")
    assert is_cap is True
    assert reason == MODEL_UNAVAILABLE
    assert failure_scope(reason) == "model_specific"

    is_cap_q, reason_q = classify_failure(1, "", "HTTP 429 quota exceeded on model foo")
    assert is_cap_q is True
    assert reason_q == "quota_rate_limit"
    assert failure_scope(reason_q) == "provider_account"

    is_cap_5h, reason_5h = classify_failure(1, "You've hit your 5-hour limit · resets 3:20pm (America/Chicago)", "")
    assert is_cap_5h is True
    assert reason_5h == "quota_rate_limit"
    assert failure_scope(reason_5h) == "provider_account"

    is_cap_a, reason_a = classify_failure(1, "", "401 unauthorized: please log in")
    assert is_cap_a is True
    assert reason_a == "authentication_failure"
    assert failure_scope(reason_a) == "provider_account"

    record = model_qualification_record(
        provider="agy",
        configured_model="gemini-4-neon-high",
        authorized_models=("gemini-4-neon-high", "claude-sonnet-5-5-medium"),
        available_models=("gemini-4-neon-high",),
        requested_model="gemini-4-neon-high",
        verified_effective_model="gemini-4-neon-high",
    )
    assert record["configured_model"] == "gemini-4-neon-high"
    assert record["authorized_model"] == "gemini-4-neon-high"
    assert record["available_model"] == "gemini-4-neon-high"
    assert record["requested_model"] == "gemini-4-neon-high"
    assert record["verified_effective_model"] == "gemini-4-neon-high"
    assert record["effective_model_verified"] is True

    unsupported = discover_provider_models("claude")
    assert unsupported["status"] == "DISCOVERY_UNSUPPORTED"
    assert unsupported["available_models"] == []


def test_alias_and_unverified_effective_model_checks() -> None:
    assert canonical_model_id("models/Claude-Sonnet-4-5:latest") == "claude-sonnet-4-5"
    ok_alias, reason_alias = models_are_distinct(
        "sonnet-alias", "claude-sonnet-4-5",
        "claude-sonnet-4-5:latest", "claude-sonnet-4-5",
        aliases={"sonnet-alias": "claude-sonnet-4-5"},
        require_verified_effective=True,
    )
    assert ok_alias is False
    assert reason_alias == "model_alias_collision"

    ok_unverified, reason_unverified = models_are_distinct(
        "model-a", None, "model-b", "model-b", require_verified_effective=True,
    )
    assert ok_unverified is False
    assert reason_unverified == "effective_model_unverified"

    assert extract_verified_effective_model('{"type":"result","result":"ok","usage":{"model":"gpt-5-codex"},"provenance":"provider"}') == "gpt-5-codex"
    assert extract_verified_effective_model("plain text without model telemetry") is None
    # Standalone JSON without provider result/turn envelope must NOT be accepted
    assert extract_verified_effective_model('{"usage":{"model":"spoofed-model"},"provenance":"provider"}') is None
    assert extract_verified_effective_model('{"effective_model":"spoofed-model"}') is None

    # Cyclic alias chains fail closed
    assert canonical_model_id("a", {"a": "b", "b": "a"}) is None
    ok_cycle, _ = models_are_distinct(
        "a", "a", "b", "b", aliases={"a": "b", "b": "a"}, require_verified_effective=True,
    )
    assert ok_cycle is False

    # Unapproved provider-side model substitution fails closed
    ok_unauth, reason_unauth = models_are_distinct(
        "m1", "m1", "m2", "unapproved-model",
        require_verified_effective=True,
        authorized_models=("m1", "m2"),
    )
    assert ok_unauth is False
    assert reason_unauth == "effective_model_not_authorized"


# --- Scenario A: Multiple providers available -> prefers independent providers (Priority 1) ---

def test_scenario_a_prefers_independent_providers_over_same_provider_models(tmp_path: Path) -> None:
    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    stub_b = _make_dual_role_stub(tmp_path, "prov_b", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha", "beta"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "provider_selection_policy": "priority",
            "pools": {"IMPLEMENT": ["alpha", "beta"], "REVIEW": ["alpha", "beta"]},
        },
        "providers": {
            "alpha": {
                "command": _cmd(stub_a),
                "priority": 1,
                "models": ["model-alpha", "model-alpha-review"],
            },
            "beta": {
                "command": _cmd(stub_b),
                "priority": 2,
                "models": ["model-beta"],
            },
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        _create_task(store, project, "task-a", baseline)
        config = load_config(project, detect_remote=False)
        adapters = adapters_from_config(config, unattended=True)
        pools = configured_stage_pools(config, adapters)
        pool = ProviderPool(
            adapters, pools, project=project, require_independent=True,
            policy="priority", log=ProviderLog(echo=False),
            allow_same_provider_model_independence=config.allow_same_provider_model_independence,
        )
        impl_result = PooledExecutor(pool).run(store, "task-a", None, project)
        assert impl_result.status is ExecutionStatus.SUCCEEDED
        assert impl_result.candidate_sha is not None

        reviewer = Reviewer(review_pool=pool, require_independent=True)
        review_status = reviewer.review(store, "task-a", impl_result.candidate_sha, project)
        assert review_status is EvidenceStatus.PASSED

        bound = contract_for_candidate(store, "task-a", impl_result.candidate_sha, project)
        [receipt] = store.bound_evidence_payloads("task-a", impl_result.candidate_sha, EvidenceKind.REVIEW, bound.digest)
        assert receipt["implementer_provider"] == "alpha"
        # Priority 1: beta (independent provider) chosen over alpha's second model even though alpha has higher priority
        assert receipt["review_provider"] == "beta"
        assert receipt["independence_basis"] == "independent_provider"
        assert independent_review_verified(receipt)


# --- Scenario B: Preferred provider unavailable -> selects another qualified independent provider ---

def test_scenario_b_preferred_provider_unavailable_falls_back_to_independent_provider(tmp_path: Path) -> None:
    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    stub_b = _make_dual_role_stub(tmp_path, "prov_b", log_file)
    stub_c = _make_dual_role_stub(tmp_path, "prov_c", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha", "beta", "gamma"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "provider_selection_policy": "priority",
            "pools": {"IMPLEMENT": ["alpha", "beta", "gamma"], "REVIEW": ["beta", "gamma", "alpha"]},
        },
        "providers": {
            "alpha": {"command": _cmd(stub_a), "priority": 1, "models": ["model-alpha", "model-alpha-2"]},
            "beta": {"command": _cmd(stub_b), "priority": 2, "models": ["quota-exhausted-beta"]},
            "gamma": {"command": _cmd(stub_c), "priority": 3, "models": ["model-gamma"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        _create_task(store, project, "task-b", baseline)
        config = load_config(project, detect_remote=False)
        adapters = adapters_from_config(config, unattended=True)
        pool = ProviderPool(
            adapters, configured_stage_pools(config, adapters), project=project,
            require_independent=True, policy="priority", log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        impl_result = PooledExecutor(pool).run(store, "task-b", None, project)
        assert impl_result.status is ExecutionStatus.SUCCEEDED
        assert impl_result.candidate_sha is not None

        review_status = Reviewer(review_pool=pool, require_independent=True).review(
            store, "task-b", impl_result.candidate_sha, project,
        )
        assert review_status is EvidenceStatus.PASSED
        bound = contract_for_candidate(store, "task-b", impl_result.candidate_sha, project)
        [receipt] = store.bound_evidence_payloads("task-b", impl_result.candidate_sha, EvidenceKind.REVIEW, bound.digest)
        # beta failed with quota -> fell back to gamma (independent provider), NOT alpha's second model
        assert receipt["implementer_provider"] == "alpha"
        assert receipt["review_provider"] == "gamma"
        assert receipt["independence_basis"] == "independent_provider"


# --- Scenario C: Only one provider available with two verified distinct models ---

def test_scenario_c_single_provider_two_verified_distinct_models_completes_planning_and_review(tmp_path: Path) -> None:
    log_file = tmp_path / "calls.jsonl"
    stub_solo = _make_dual_role_stub(tmp_path, "solo", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["solo"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "pools": {"IMPLEMENT": ["solo"], "REVIEW": ["solo"]},
        },
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "solo",
            "challenger_provider": "solo",
            "allow_same_provider_model_independence": True,
        },
        "providers": {
            "solo": {
                "command": _cmd(stub_solo),
                "models": ["model-one", "model-two"],
            },
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        contract_hash, contract_json = _create_task(store, project, "task-c", baseline)
        config = load_config(project, detect_remote=False)

        # 1. Planning + Independent Plan Challenge on single provider with two verified distinct models
        planning_pool = governed_planning_pool(config, unattended=True)
        assert governed_planning_error(store, config, task_id="task-c", pool=planning_pool) is None
        ensure_executed_planning(
            store, project, "task-c", contract_hash,
            contract_json, baseline,
            config=config,
        )
        challenge = freeze_planning_challenge(load_planning_challenge(project, "task-c")).challenge
        assert challenge.planner_provider == "solo"
        assert challenge.challenger_provider == "solo"
        assert challenge.planner_model == "model-one"
        assert challenge.challenger_model == "model-two"
        assert challenge.independence_basis == "same_provider_distinct_verified_model"
        receipts = planning_execution_receipts(store, "task-c")
        assert receipts["planner"]["verified_effective_model"] == "model-one"
        assert receipts["challenger"]["verified_effective_model"] == "model-two"

        # 2. Implementation + Independent Review on single provider with two verified distinct models
        adapters = adapters_from_config(config, unattended=True)
        pool = ProviderPool(
            adapters, configured_stage_pools(config, adapters), project=project,
            require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        ok, diag, _, _ = pool.preflight(store)
        assert ok is True, diag

        impl_result = PooledExecutor(pool).run(store, "task-c", None, project)
        assert impl_result.status is ExecutionStatus.SUCCEEDED
        assert impl_result.candidate_sha is not None
        impl_id = implementation_identity(store, "task-c", impl_result.candidate_sha)
        assert impl_id is not None
        assert impl_id["verified_effective_model"] == "model-one"

        review_status = Reviewer(review_pool=pool, require_independent=True).review(
            store, "task-c", impl_result.candidate_sha, project,
        )
        assert review_status is EvidenceStatus.PASSED
        bound = contract_for_candidate(store, "task-c", impl_result.candidate_sha, project)
        [receipt] = store.bound_evidence_payloads("task-c", impl_result.candidate_sha, EvidenceKind.REVIEW, bound.digest)
        assert receipt["implementer_provider"] == "solo"
        assert receipt["review_provider"] == "solo"
        assert receipt["implementer_effective_model"] == "model-one"
        assert receipt["review_effective_model"] == "model-two"
        assert receipt["independence_basis"] == "same_provider_distinct_verified_model"
        assert independent_review_verified(receipt)


# --- Scenario D: Only one provider and one eligible model -> refuses to violate independence ---

def test_scenario_d_single_provider_single_model_refuses_to_violate_independence(tmp_path: Path) -> None:
    log_file = tmp_path / "calls.jsonl"
    stub_solo = _make_dual_role_stub(tmp_path, "solo", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["solo"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "pools": {"IMPLEMENT": ["solo"], "REVIEW": ["solo"]},
        },
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "solo",
            "challenger_provider": "solo",
            "allow_same_provider_model_independence": True,
        },
        "providers": {
            "solo": {"command": _cmd(stub_solo), "models": ["only-model"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        _create_task(store, project, "task-d", baseline)
        config = load_config(project, detect_remote=False)

        planning_pool = governed_planning_pool(config, unattended=True)
        err = governed_planning_error(store, config, task_id="task-d", pool=planning_pool)
        assert err is not None
        assert err.code == "planning_roles_unavailable"

        adapters = adapters_from_config(config, unattended=True)
        pool = ProviderPool(
            adapters, configured_stage_pools(config, adapters), project=project,
            require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        ok, diagnostic, _, _ = pool.preflight(store)
        assert ok is False
        assert "not_independent" in diagnostic

        impl_result = PooledExecutor(pool).run(store, "task-d", None, project)
        assert impl_result.status is ExecutionStatus.SUCCEEDED
        assert impl_result.candidate_sha is not None
        review_status = Reviewer(review_pool=pool, require_independent=True).review(
            store, "task-d", impl_result.candidate_sha, project,
        )
        assert review_status is EvidenceStatus.CAPACITY
        # Candidate is preserved
        assert store.latest_candidate("task-d")["sha"] == impl_result.candidate_sha


# --- Scenario E: Selected model unavailable -> model-specific cooldown, selects approved alternative ---

def test_scenario_e_model_unavailable_falls_back_to_next_approved_model(tmp_path: Path) -> None:
    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "pools": {"IMPLEMENT": ["alpha"], "REVIEW": ["alpha"]},
        },
        "providers": {
            "alpha": {
                "command": _cmd(stub_a),
                "models": ["missing-model-1", "model-good-impl", "model-good-review"],
            },
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        _create_task(store, project, "task-e", baseline)
        config = load_config(project, detect_remote=False)
        adapters = adapters_from_config(config, unattended=True)
        pool = ProviderPool(
            adapters, configured_stage_pools(config, adapters), project=project,
            require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        impl_result = PooledExecutor(pool).run(store, "task-e", None, project)
        assert impl_result.status is ExecutionStatus.SUCCEEDED
        assert impl_result.candidate_sha is not None

        # missing-model-1 is cooled down, while alpha remains eligible for model-good-review!
        assert "missing-model-1" in pool.cooling_models(store, "alpha", IMPLEMENT)
        verdicts = pool.evaluate(store, REVIEW, "task-e", implementer="alpha", candidate_sha=impl_result.candidate_sha)
        assert verdicts[0].eligible is True

        review_status = Reviewer(review_pool=pool, require_independent=True).review(
            store, "task-e", impl_result.candidate_sha, project,
        )
        assert review_status is EvidenceStatus.PASSED
        calls = _read_calls(log_file)
        assert [c["model"] for c in calls] == ["missing-model-1", "model-good-impl", "model-good-review"]


# --- Scenario F: Provider/account quota exhausted -> does not retry other models sharing that account ---

def test_scenario_f_provider_quota_exhausted_skips_all_models_on_same_account(tmp_path: Path) -> None:
    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    stub_b = _make_dual_role_stub(tmp_path, "prov_b", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha", "beta"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "provider_selection_policy": "priority",
            "pools": {"IMPLEMENT": ["alpha", "beta"], "REVIEW": ["alpha", "beta"]},
        },
        "providers": {
            "alpha": {
                "command": _cmd(stub_a),
                "priority": 1,
                "models": ["quota-exhausted-m1", "model-alpha-m2", "model-alpha-m3"],
            },
            "beta": {
                "command": _cmd(stub_b),
                "priority": 2,
                "models": ["model-beta-1", "model-beta-2"],
            },
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        _create_task(store, project, "task-f", baseline)
        config = load_config(project, detect_remote=False)
        adapters = adapters_from_config(config, unattended=True)
        pool = ProviderPool(
            adapters, configured_stage_pools(config, adapters), project=project,
            require_independent=True, policy="priority", log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        impl_result = PooledExecutor(pool).run(store, "task-f", None, project)
        assert impl_result.status is ExecutionStatus.SUCCEEDED
        calls = _read_calls(log_file)
        # alpha hit quota on m1 -> NEVER called m2 or m3; moved directly to beta!
        alpha_calls = [c for c in calls if c["stub"] == "prov_a"]
        assert len(alpha_calls) == 1
        assert alpha_calls[0]["model"] == "quota-exhausted-m1"
        assert any(c["stub"] == "prov_b" and c["model"] == "model-beta-1" for c in calls)


# --- Scenario G: Restart during fallback preserves task, candidate, receipts, spec bindings, and cooldown state ---

def test_scenario_g_restart_during_fallback_preserves_state_and_cooldowns(tmp_path: Path) -> None:
    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "pools": {"IMPLEMENT": ["alpha"], "REVIEW": ["alpha"]},
        },
        "providers": {
            "alpha": {
                "command": _cmd(stub_a),
                "models": ["missing-model-1", "model-impl", "model-review"],
            },
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    contract_hash, _ = _create_task(store, project, "task-g", baseline)
    config = load_config(project, detect_remote=False)
    adapters = adapters_from_config(config, unattended=True)
    pool = ProviderPool(
        adapters, configured_stage_pools(config, adapters), project=project,
        require_independent=True, log=ProviderLog(echo=False),
        allow_same_provider_model_independence=True,
    )
    impl_result = PooledExecutor(pool).run(store, "task-g", None, project)
    assert impl_result.status is ExecutionStatus.SUCCEEDED
    candidate_sha = impl_result.candidate_sha
    assert candidate_sha is not None
    # Simulate process restart: close Store completely and build fresh Store + Config + Pool
    store.close()

    reopened = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    with closing(reopened):
        assert reopened.get_task("task-g") is not None
        assert reopened.latest_candidate("task-g")["sha"] == candidate_sha
        assert reopened.task_contract("task-g")["digest"] == contract_hash
        impl_id = implementation_identity(reopened, "task-g", candidate_sha)
        assert impl_id is not None and impl_id["verified_effective_model"] == "model-impl"

        restarted_config = load_config(project, detect_remote=False)
        restarted_adapters = adapters_from_config(restarted_config, unattended=True)
        restarted_pool = ProviderPool(
            restarted_adapters, configured_stage_pools(restarted_config, restarted_adapters),
            project=project, require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        # Cooldown for missing-model-1 survived restart
        assert "missing-model-1" in restarted_pool.cooling_models(reopened, "alpha", REVIEW)

        review_status = Reviewer(review_pool=restarted_pool, require_independent=True).review(
            reopened, "task-g", candidate_sha, project,
        )
        assert review_status is EvidenceStatus.PASSED
        calls = _read_calls(log_file)
        # After restart, missing-model-1 was NOT retried during review; model-review ran directly
        assert [c["model"] for c in calls] == ["missing-model-1", "model-impl", "model-review"]


# --- Scenario H: Same model presented under different aliases -> refuses false independence ---

def test_scenario_h_same_model_under_different_aliases_refuses_false_independence(tmp_path: Path) -> None:
    log_file = tmp_path / "calls.jsonl"
    stub_solo = _make_dual_role_stub(tmp_path, "solo", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["solo"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "pools": {"IMPLEMENT": ["solo"], "REVIEW": ["solo"]},
        },
        "providers": {
            "solo": {
                "command": _cmd(stub_solo),
                # Two distinct strings that both resolve at runtime to verified effective model 'model-alpha'
                "models": ["model-alpha", "alias-target-a"],
            },
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        _create_task(store, project, "task-h", baseline)
        config = load_config(project, detect_remote=False)
        adapters = adapters_from_config(config, unattended=True)
        pool = ProviderPool(
            adapters, configured_stage_pools(config, adapters), project=project,
            require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        impl_result = PooledExecutor(pool).run(store, "task-h", None, project)
        assert impl_result.status is ExecutionStatus.SUCCEEDED
        assert impl_result.candidate_sha is not None

        review_status = Reviewer(review_pool=pool, require_independent=True).review(
            store, "task-h", impl_result.candidate_sha, project,
        )
        # Runtime effective model collided ('model-alpha' == 'model-alpha') -> REFUSED!
        assert review_status is EvidenceStatus.CAPACITY
        bound = contract_for_candidate(store, "task-h", impl_result.candidate_sha, project)
        assert not store.has_bound_evidence("task-h", impl_result.candidate_sha, EvidenceKind.REVIEW, bound.digest)


# --- Scenario I: Missing or unverified effective-model evidence -> refuses to manufacture independence ---

def test_scenario_i_unverified_effective_model_refuses_same_provider_independence(tmp_path: Path) -> None:
    log_file = tmp_path / "calls.jsonl"
    stub_solo = _make_dual_role_stub(tmp_path, "solo", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["solo"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "pools": {"IMPLEMENT": ["solo"], "REVIEW": ["solo"]},
        },
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "solo",
            "challenger_provider": "solo",
            "allow_same_provider_model_independence": True,
        },
        "providers": {
            "solo": {
                "command": _cmd(stub_solo),
                "models": ["model-one", "unverified-model-two"],
            },
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        contract_hash, contract_json = _create_task(store, project, "task-i", baseline)
        config = load_config(project, detect_remote=False)

        # Planning refuses unverified challenger effective model
        with pytest.raises(PlanningExecutionError) as exc_info:
            ensure_executed_planning(
                store, project, "task-i", contract_hash,
                contract_json, baseline,
                config=config,
            )
        assert exc_info.value.code == "effective_model_unverified"

        # Review also refuses unverified effective model on same provider
        adapters = adapters_from_config(config, unattended=True)
        pool = ProviderPool(
            adapters, configured_stage_pools(config, adapters), project=project,
            require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        impl_result = PooledExecutor(pool).run(store, "task-i", None, project)
        assert impl_result.status is ExecutionStatus.SUCCEEDED
        assert impl_result.candidate_sha is not None
        review_status = Reviewer(review_pool=pool, require_independent=True).review(
            store, "task-i", impl_result.candidate_sha, project,
        )
        assert review_status is EvidenceStatus.CAPACITY
        bound = contract_for_candidate(store, "task-i", impl_result.candidate_sha, project)
        assert not store.has_bound_evidence("task-i", impl_result.candidate_sha, EvidenceKind.REVIEW, bound.digest)


# --- Scenario J: Existing configurations without model routing preserve existing behavior ---

def test_scenario_j_existing_config_without_model_routing_preserves_behavior(tmp_path: Path) -> None:
    config_data = {
        "authorization": {"unattended_providers": ["codex"]},
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "codex",
            "challenger_provider": "codex",
        },
        "providers": {
            "codex": {"command": f"{sys.executable} -c pass"},
        },
    }
    project, store, _ = _init_repo(tmp_path, config_data)
    with closing(store), pytest.raises(ConfigValidationError, match="must be different"):
        load_config(project, detect_remote=False)


# --- Regression tests for Audit Defects 1-4 ---

def test_defect_1_extract_verified_effective_model_parses_real_claude_and_grok_model_usage() -> None:
    claude_stdout = json.dumps({
        "type": "result",
        "result": '{"decision":"PASS","findings":[]}',
        "session_id": "c60942d5-4928-43b3-b712-51831c7b2606",
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 2, "output_tokens": 4},
        "modelUsage": {
            "claude-sonnet-5": {"inputTokens": 2, "outputTokens": 4, "costUSD": 0.01},
        },
    })
    assert extract_verified_effective_model(claude_stdout) == "claude-sonnet-5"

    grok_stdout = json.dumps({
        "text": '{"decision":"PASS","findings":[]}',
        "stopReason": "end_turn",
        "sessionId": "01a27bbb-d65b-7623-b2c7-e611bc7e7300",
        "requestId": "9791a7eb-ffc0-4175-94db-872ac6aa0c4d",
        "usage": {"input_tokens": 17650, "output_tokens": 23},
        "modelUsage": {
            "grok-4.7": {"inputTokens": 17650, "outputTokens": 23, "modelCalls": 1, "costUSD": 0.036},
        },
    })
    assert extract_verified_effective_model(grok_stdout) == "grok-4.7"

    # Ambiguous multi-model modelUsage must fail closed
    ambiguous = json.dumps({
        "type": "result",
        "result": "ok",
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "modelUsage": {
            "claude-sonnet-5": {"inputTokens": 5},
            "claude-opus-5": {"inputTokens": 5},
        },
    })
    assert extract_verified_effective_model(ambiguous) is None

    # Empty stopReason/sessionId or empty modelUsage stats must fail closed
    empty_stats = json.dumps({
        "text": "ok", "stopReason": "end_turn", "sessionId": "s1",
        "usage": {"input_tokens": 1}, "modelUsage": {"grok-4.7": {}},
    })
    assert extract_verified_effective_model(empty_stats) is None
    empty_stop = json.dumps({
        "text": "ok", "stopReason": "", "sessionId": "s1",
        "usage": {"input_tokens": 1}, "modelUsage": {"grok-4.7": {"inputTokens": 1}},
    })
    assert extract_verified_effective_model(empty_stop) is None

    # Explicit provenance denying or omitting model identity must NOT be bypassed by modelUsage
    denied_prov = json.dumps({
        "type": "result", "result": "ok",
        "usage": {"input_tokens": 1, "provenance": {"model": "unverified"}},
        "modelUsage": {"claude-sonnet-5": {"inputTokens": 1}},
    })
    assert extract_verified_effective_model(denied_prov) is None

    omitted_prov = json.dumps({
        "type": "result", "result": "ok",
        "usage": {"input_tokens": 1, "provenance": {"input_tokens": "PROVIDER_REPORTED"}},
        "modelUsage": {"claude-sonnet-5": {"inputTokens": 1}},
    })
    assert extract_verified_effective_model(omitted_prov) is None

    # Positive PROVIDER_REPORTED provenance is accepted
    positive_prov = json.dumps({
        "type": "result", "result": "ok",
        "usage": {"input_tokens": 1, "provenance": {"model": "PROVIDER_REPORTED"}},
        "modelUsage": {"claude-sonnet-5": {"inputTokens": 1}},
    })
    assert extract_verified_effective_model(positive_prov) == "claude-sonnet-5"

    # Denied turn.completed with null/missing usage followed by valid result must still fail closed
    denied_null_usage = (
        json.dumps({"type": "turn.completed", "usage": None, "provenance": {"model": "UNKNOWN"}})
        + "\n"
        + json.dumps({"type": "result", "result": "ok", "usage": {"input_tokens": 2, "model": "claude-sonnet-5"}, "provenance": "PROVIDER_REPORTED"})
    )
    assert extract_verified_effective_model(denied_null_usage) is None

    # Unhashable type field (list/dict) with or without usage must fail closed without TypeError
    assert extract_verified_effective_model(json.dumps({"type": ["result"], "usage": {"input_tokens": 1}})) is None
    assert extract_verified_effective_model(json.dumps({"type": {"nested": 1}, "usage": None})) is None

    # Explicit null provenance must fail closed; scalar PROVIDER_REPORTED with top-level model succeeds
    null_prov = json.dumps({
        "type": "result", "result": "ok",
        "usage": {"input_tokens": 1, "provenance": None},
        "modelUsage": {"claude-sonnet-5": {"inputTokens": 1}},
    })
    assert extract_verified_effective_model(null_prov) is None

    top_level_model = json.dumps({
        "type": "result", "result": "ok", "model": "claude-sonnet-5",
        "usage": {"input_tokens": 1}, "provenance": "PROVIDER_REPORTED",
    })
    assert extract_verified_effective_model(top_level_model) == "claude-sonnet-5"

    # Typed result/turn.completed with missing/null usage and conflicting top-level model must fail closed
    conflicting_null_usage = (
        json.dumps({"type": "turn.completed", "usage": None, "model": "claude-opus-5", "provenance": "PROVIDER_REPORTED"})
        + "\n"
        + json.dumps({"type": "result", "result": "ok", "usage": {"input_tokens": 2, "model": "claude-sonnet-5"}, "provenance": "PROVIDER_REPORTED"})
    )
    assert extract_verified_effective_model(conflicting_null_usage) is None

    # Headless result with missing/null usage and conflicting modelUsage must also fail closed
    headless_conflicting_null_usage = (
        json.dumps({"stopReason": "end_turn", "sessionId": "s1", "usage": None, "modelUsage": {"grok-4.7": {"inputTokens": 1}}})
        + "\n"
        + json.dumps({"type": "result", "result": "ok", "usage": {"input_tokens": 2, "model": "claude-sonnet-5"}, "provenance": "PROVIDER_REPORTED"})
    )
    assert extract_verified_effective_model(headless_conflicting_null_usage) is None

    # Headless result with null usage and explicit negative provenance (even without model/modelUsage) must fail closed
    headless_denied_no_model = (
        json.dumps({"stopReason": "end_turn", "sessionId": "s1", "usage": None, "provenance": {"model": "UNKNOWN"}})
        + "\n"
        + json.dumps({"type": "result", "result": "ok", "usage": {"input_tokens": 2, "model": "claude-sonnet-5"}, "provenance": "PROVIDER_REPORTED"})
    )
    assert extract_verified_effective_model(headless_denied_no_model) is None


def test_defect_2_same_provider_distinct_verified_models_accepted_by_efficiency_and_evidence_report(tmp_path: Path) -> None:
    from stagemesh.efficiency import _recorded_adverse_completion
    from stagemesh.review_evidence_report import (
        REQUIREMENT_ADVERSE,
        SCHEMA,
        sign_review_evidence,
        verify_review_evidence,
    )

    log_file = tmp_path / "calls.jsonl"
    stub_solo = _make_dual_role_stub(tmp_path, "solo", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["solo"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "pools": {"IMPLEMENT": ["solo"], "REVIEW": ["solo"]},
        },
        "providers": {
            "solo": {"command": _cmd(stub_solo), "models": ["model-impl", "model-normal", "model-adverse"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        contract_hash, _ = _create_task(store, project, "task-d2", baseline)
        config = load_config(project, detect_remote=False)
        adapters = adapters_from_config(config, unattended=True)
        pool = ProviderPool(
            adapters, configured_stage_pools(config, adapters), project=project,
            require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        res = PooledExecutor(pool).run(store, "task-d2", None, project)
        assert res.status is ExecutionStatus.SUCCEEDED and res.candidate_sha is not None
        reviewer = Reviewer(review_pool=pool, require_independent=True, separate_roles=True)
        assert reviewer.review(store, "task-d2", res.candidate_sha, project) is EvidenceStatus.PASSED
        assert reviewer.review(store, "task-d2", res.candidate_sha, project) is EvidenceStatus.PASSED

        bound = contract_for_candidate(store, "task-d2", res.candidate_sha, project)
        payloads = store.bound_evidence_payloads("task-d2", res.candidate_sha, EvidenceKind.REVIEW, bound.digest)
        adverse_payload = payloads[-1]
        normal_role = adverse_payload["review_roles"]["normal"]
        adverse_role = adverse_payload["review_roles"]["adverse"]
        # Frozen per-role policies allow valid pair and adverse_gate; stripping normal role policy fails closed
        from stagemesh.review import adverse_gate
        assert adverse_gate(store, "task-d2", res.candidate_sha, bound.digest, reviewer.adverse_policy).allowed is True
        assert independent_review_verified(adverse_payload) is True
        assert isinstance(adverse_payload["implementation_command_identity"].get("model_policy"), dict)
        assert isinstance(adverse_payload["review_command_identity"].get("model_policy"), dict)
        # Stripping frozen model_policy or downgrading independence_basis must fail closed
        impl_no_pol = {k: v for k, v in adverse_payload["implementation_command_identity"].items() if k != "model_policy"}
        rev_no_pol = {k: v for k, v in adverse_payload["review_command_identity"].items() if k != "model_policy"}
        assert independent_review_verified({**adverse_payload, "implementation_command_identity": impl_no_pol}) is False
        assert independent_review_verified({**adverse_payload, "review_command_identity": rev_no_pol}) is False
        assert independent_review_verified({**adverse_payload, "independence_basis": "same_provider_distinct_command"}) is False
        assert independent_review_verified({k: v for k, v in adverse_payload.items() if k != "independence_basis"}) is False
        assert _recorded_adverse_completion(adverse_payload, adverse_role, normal_role, "PASSED") is True
        normal_without_policy = {k: v for k, v in normal_role.items() if k != "model_policy"}
        assert _recorded_adverse_completion(adverse_payload, adverse_role, normal_without_policy, "PASSED") is False

        impl_id = implementation_identity(store, "task-d2", res.candidate_sha)
        assert impl_id is not None and isinstance(impl_id.get("model_policy"), dict)
        doc = {
            "schema": SCHEMA,
            "repository": "acme/demo",
            "task_id": "task-d2",
            "requirement": REQUIREMENT_ADVERSE,
            "head_sha": res.candidate_sha,
            "candidate_sha": res.candidate_sha,
            "contract_hash": contract_hash,
            "baseline_sha": baseline,
            "policy_digest": adverse_payload["adverse_policy_digest"],
            "implementer": {
                "provider": impl_id["provider"],
                "command_digest": impl_id["command_digest"],
                "alias_digests": impl_id["alias_digests"],
                "execution_id": impl_id["execution_ids"][0],
                "requested_model": impl_id["requested_model"],
                "verified_effective_model": impl_id["verified_effective_model"],
                "model_policy": impl_id["model_policy"],
            },
            "reviews": {
                "normal": {
                    "provider": normal_role["provider"],
                    "command_digest": normal_role["command_digest"],
                    "alias_digests": normal_role["alias_digests"],
                    "execution_id": normal_role["execution_id"],
                    "requested_model": normal_role["requested_model"],
                    "verified_effective_model": normal_role["verified_effective_model"],
                    "model_policy": normal_role["model_policy"],
                    "verdict": "PASS",
                    "findings": [],
                    "completed": True,
                },
                "adverse": {
                    "provider": adverse_role["provider"],
                    "command_digest": adverse_role["command_digest"],
                    "alias_digests": adverse_role["alias_digests"],
                    "execution_id": adverse_role["execution_id"],
                    "requested_model": adverse_role["requested_model"],
                    "verified_effective_model": adverse_role["verified_effective_model"],
                    "model_policy": adverse_role["model_policy"],
                    "verdict": "PASS",
                    "findings": [],
                    "completed": True,
                },
            },
        }
        key = b"k" * 32
        envelope = sign_review_evidence(doc, key)
        # Default policy (allow_same_provider_model_independence=False) still rejects same_provider
        rejected = verify_review_evidence(
            envelope,
            approved_requirement=REQUIREMENT_ADVERSE,
            expected_repository="acme/demo",
            expected_task_id="task-d2",
            expected_head_sha=res.candidate_sha,
            expected_candidate_sha=res.candidate_sha,
            expected_contract_hash=contract_hash,
            expected_baseline_sha=baseline,
            expected_policy_digest=adverse_payload["adverse_policy_digest"],
            signing_key=key,
        )
        assert rejected.accepted is False and "same_provider" in rejected.failures

        # Opt-in without an authorized_models allowlist must still fail closed
        no_allowlist = verify_review_evidence(
            envelope,
            approved_requirement=REQUIREMENT_ADVERSE,
            expected_repository="acme/demo",
            expected_task_id="task-d2",
            expected_head_sha=res.candidate_sha,
            expected_candidate_sha=res.candidate_sha,
            expected_contract_hash=contract_hash,
            expected_baseline_sha=baseline,
            expected_policy_digest=adverse_payload["adverse_policy_digest"],
            signing_key=key,
            allow_same_provider_model_independence=True,
        )
        assert no_allowlist.accepted is False and "same_provider" in no_allowlist.failures

        # Explicitly authorized policy with authorized models accepts distinct verified models
        report = verify_review_evidence(
            envelope,
            approved_requirement=REQUIREMENT_ADVERSE,
            expected_repository="acme/demo",
            expected_task_id="task-d2",
            expected_head_sha=res.candidate_sha,
            expected_candidate_sha=res.candidate_sha,
            expected_contract_hash=contract_hash,
            expected_baseline_sha=baseline,
            expected_policy_digest=adverse_payload["adverse_policy_digest"],
            signing_key=key,
            allow_same_provider_model_independence=True,
            authorized_models={"solo": ("model-impl", "model-normal", "model-adverse")},
        )
        assert report.accepted is True, report.failures


def test_defect_3_evaluate_still_runs_governed_review_problem_for_same_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import stagemesh.provider_pool as pp

    log_file = tmp_path / "calls.jsonl"
    stub_solo = _make_dual_role_stub(tmp_path, "solo", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["solo"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "pools": {"IMPLEMENT": ["solo"], "REVIEW": ["solo"]},
        },
        "providers": {
            "solo": {"command": _cmd(stub_solo), "models": ["model-one", "model-two"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        _create_task(store, project, "task-d3", baseline)
        config = load_config(project, detect_remote=False)
        adapters = adapters_from_config(config, unattended=True)
        pool = ProviderPool(
            adapters, configured_stage_pools(config, adapters), project=project,
            require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        res = PooledExecutor(pool).run(store, "task-d3", None, project)
        assert res.status is ExecutionStatus.SUCCEEDED and res.candidate_sha is not None

        seen_variants: list[list[str]] = []
        def fake_governed_problem(*_args, **kwargs):
            variants = kwargs.get("variants") or []
            seen_variants.append([v.requested_model_for("review") for v in variants])
            return "operation_review_not_independent"

        monkeypatch.setattr(pp, "_governed_review_problem", fake_governed_problem)
        verdicts = pool.evaluate(store, REVIEW, "task-d3", implementer="solo", project=project, candidate_sha=res.candidate_sha)
        assert seen_variants == [["model-two"]]
        assert verdicts[0].eligible is False
        assert verdicts[0].reason == "operation_review_not_independent"


def test_defect_4_non_governed_planning_with_provider_models_uses_model_pool(tmp_path: Path) -> None:
    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    stub_b = _make_dual_role_stub(tmp_path, "prov_b", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha", "beta"]},
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "alpha",
            "challenger_provider": "beta",
        },
        "providers": {
            "alpha": {"command": _cmd(stub_a), "models": ["missing-model-1", "alpha-good"]},
            "beta": {"command": _cmd(stub_b), "models": ["beta-good"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        contract_hash, contract_json = _create_task(store, project, "task-d4", baseline)
        config = load_config(project, detect_remote=False)
        ensure_executed_planning(store, project, "task-d4", contract_hash, contract_json, baseline, config=config)
        calls = _read_calls(log_file)
        assert any(c["stub"] == "prov_a" and c["model"] == "alpha-good" for c in calls)
        assert any(c["stub"] == "prov_b" and c["model"] == "beta-good" for c in calls)


def test_defect_2_retroactive_same_provider_policy_cannot_authorize_prior_candidate(tmp_path: Path) -> None:
    """A candidate implemented when allow_same_provider_model_independence=False cannot be accepted
    by a later same-provider review after the policy is toggled on."""
    log_file = tmp_path / "calls.jsonl"
    stub_solo = _make_dual_role_stub(tmp_path, "solo", log_file)
    config_off = {
        "authorization": {"unattended_providers": ["solo"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": False,
            "pools": {"IMPLEMENT": ["solo"], "REVIEW": ["solo"]},
        },
        "providers": {
            "solo": {"command": _cmd(stub_solo), "models": ["model-impl", "model-review"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_off)
    with closing(store):
        _create_task(store, project, "task-retro", baseline)
        cfg_off = load_config(project, detect_remote=False)
        adapters_off = adapters_from_config(cfg_off, unattended=True)
        pool_off = ProviderPool(
            adapters_off, configured_stage_pools(cfg_off, adapters_off), project=project,
            require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=False,
        )
        res = PooledExecutor(pool_off).run(store, "task-retro", None, project)
        assert res.status is ExecutionStatus.SUCCEEDED and res.candidate_sha is not None
        impl_id = implementation_identity(store, "task-retro", res.candidate_sha)
        assert impl_id is not None and "model_policy" not in impl_id

        # Now toggle allow_same_provider_model_independence=True and attempt same-provider review
        config_on = {
            **config_off,
            "routing": {**config_off["routing"], "allow_same_provider_model_independence": True},
        }
        (project / ".stagemesh" / "config.json").write_text(json.dumps(config_on), encoding="utf-8")
        cfg_on = load_config(project, detect_remote=False)
        adapters_on = adapters_from_config(cfg_on, unattended=True)
        pool_on = ProviderPool(
            adapters_on, configured_stage_pools(cfg_on, adapters_on), project=project,
            require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        reviewer = Reviewer(review_pool=pool_on, require_independent=True)
        status = reviewer.review(store, "task-retro", res.candidate_sha, project)
        assert status is EvidenceStatus.CAPACITY
        bound = contract_for_candidate(store, "task-retro", res.candidate_sha, project)
        assert store.bound_evidence_payloads("task-retro", res.candidate_sha, EvidenceKind.REVIEW, bound.digest) == []
        # Reviewer must be excluded at dispatch time without even invoking the same-provider CLI
        assert len(_read_calls(log_file)) == 1


def test_adverse_review_prefers_cross_provider_over_same_provider_normal_reviewer(tmp_path: Path) -> None:
    """When A implements, B performs normal review, and C is qualified for adverse review,
    adverse review must prefer C (Priority 1 cross-provider) over a second model on B (Priority 2)."""
    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    stub_b = _make_dual_role_stub(tmp_path, "prov_b", log_file)
    stub_c = _make_dual_role_stub(tmp_path, "prov_c", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["prov_a", "prov_b", "prov_c"]},
        "routing": {
            "require_independent_review": True,
            "allow_same_provider_model_independence": True,
            "pools": {"IMPLEMENT": ["prov_a"], "REVIEW": ["prov_b", "prov_c"]},
        },
        "providers": {
            "prov_a": {"command": _cmd(stub_a), "models": ["a-1"]},
            "prov_b": {"command": _cmd(stub_b), "models": ["b-1", "b-2"]},
            "prov_c": {"command": _cmd(stub_c), "models": ["c-1"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        _create_task(store, project, "task-adv-p1", baseline)
        config = load_config(project, detect_remote=False)
        adapters = adapters_from_config(config, unattended=True)
        pool = ProviderPool(
            adapters, configured_stage_pools(config, adapters), project=project,
            require_independent=True, log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        res = PooledExecutor(pool).run(store, "task-adv-p1", None, project)
        assert res.status is ExecutionStatus.SUCCEEDED and res.candidate_sha is not None
        reviewer = Reviewer(review_pool=pool, require_independent=True, separate_roles=True)
        assert reviewer.review(store, "task-adv-p1", res.candidate_sha, project) is EvidenceStatus.PASSED
        assert reviewer.review(store, "task-adv-p1", res.candidate_sha, project) is EvidenceStatus.PASSED
        bound = contract_for_candidate(store, "task-adv-p1", res.candidate_sha, project)
        payloads = store.bound_evidence_payloads("task-adv-p1", res.candidate_sha, EvidenceKind.REVIEW, bound.digest)
        adverse_payload = payloads[-1]
        assert adverse_payload["review_roles"]["normal"]["provider"] == "prov_b"
        assert adverse_payload["review_roles"]["adverse"]["provider"] == "prov_c"


def test_planner_only_config_with_models_does_not_require_challenger(tmp_path: Path) -> None:
    """Adding a model list to a planner-only non-governed config with require_plan_challenge=False
    must still succeed without requiring an independent challenger."""
    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha"]},
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": False,
            "planner_provider": "alpha",
        },
        "providers": {
            "alpha": {"command": _cmd(stub_a), "models": ["alpha-1"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        contract_hash, contract_json = _create_task(store, project, "task-plan-only", baseline)
        config = load_config(project, detect_remote=False)
        ensure_executed_planning(store, project, "task-plan-only", contract_hash, contract_json, baseline, config=config)
        calls = _read_calls(log_file)
        assert len(calls) == 1
        assert calls[0]["stub"] == "prov_a" and calls[0]["model"] == "alpha-1"


def test_planner_revision_refuses_unverified_or_colliding_same_provider_effective_model(tmp_path: Path) -> None:
    """Automatic same-provider planner revision must verify effective model distinctness against the retained challenger."""
    from stagemesh.planning_execution import (
        _freeze_planner_revision_with_independence,
        _last_planning_model_evidence,
    )

    log_file = tmp_path / "calls.jsonl"
    stub_solo = _make_dual_role_stub(tmp_path, "solo", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["solo"]},
        "providers": {
            "solo": {"command": _cmd(stub_solo), "models": ["plan-m", "chal-m"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        contract_hash, _ = _create_task(store, project, "task-rev-check", baseline)
        config = load_config(project, detect_remote=False)
        adapter = adapters_from_config(config, unattended=True)[0].with_model("plan-m", "review")
        challenger = {
            "provider": "solo",
            "requested_model": "chal-m",
            "verified_effective_model": "chal-m",
        }
        token = _last_planning_model_evidence.set(("plan-m", "chal-m"))
        try:
            with pytest.raises(PlanningExecutionError) as exc_info:
                _freeze_planner_revision_with_independence(
                    {}, contract_hash, baseline, project, challenger, adapter, allow_same_provider_models=True,
                )
            assert exc_info.value.code == "planning_roles_not_independent"
        finally:
            _last_planning_model_evidence.reset(token)

        token = _last_planning_model_evidence.set(("plan-m", None))
        try:
            with pytest.raises(PlanningExecutionError) as exc_info:
                _freeze_planner_revision_with_independence(
                    {}, contract_hash, baseline, project, challenger, adapter, allow_same_provider_models=True,
                )
            assert exc_info.value.code == "effective_model_unverified"
        finally:
            _last_planning_model_evidence.reset(token)


def test_restore_completed_planning_skips_stale_spec_before_retirement(tmp_path: Path) -> None:
    """When a task's baseline advances while an unchallenged planning spec exists for the old baseline,
    ensure_executed_planning must retire the stale spec instead of failing with planning_operation_artifact_changed
    inside _restore_completed_planning."""
    from stagemesh.spec_planning import planning_artifact_paths, planning_challenge_path

    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    stub_b = _make_dual_role_stub(tmp_path, "prov_b", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha", "beta"]},
        "governance_profile": "governed-sdd",
        "github": {"owner": "acme", "repo": "demo"},
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "alpha",
            "challenger_provider": "beta",
            "approval_authority": {
                "version": 1,
                "authority_id": "project-owner:acme/demo",
                "approver_id": "github:tester",
            },
        },
        "providers": {
            "alpha": {"command": _cmd(stub_a)},
            "beta": {"command": _cmd(stub_b)},
        },
    }
    project, store, old_baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        contract_hash, contract_json = _create_task(store, project, "task-stale-restore", old_baseline)
        cfg = load_config(project, detect_remote=False)
        ensure_executed_planning(store, project, "task-stale-restore", contract_hash, contract_json, old_baseline, config=cfg)
        # Simulate an unchallenged spec on the old baseline (challenge removed before baseline moved)
        planning_challenge_path(project, "task-stale-restore").unlink()

        # Advance repo baseline to a new commit so stored spec is now stale
        (project / "app.txt").write_text("VALUE=new_base\n", encoding="utf-8")
        _git(project, "add", "app.txt")
        _git(project, "commit", "-m", "advance baseline")
        new_baseline = _git(project, "rev-parse", "HEAD")
        store.conn.execute("UPDATE task_baselines SET baseline_sha=? WHERE task_id=?", (new_baseline, "task-stale-restore"))
        store.conn.execute("UPDATE task_contracts SET baseline_sha=? WHERE task_id=?", (new_baseline, "task-stale-restore"))
        store.conn.commit()

        # Must retire the stale spec and produce a fresh plan+challenge on new_baseline
        ensure_executed_planning(store, project, "task-stale-restore", contract_hash, contract_json, new_baseline, config=cfg)
        spec_path, _ = planning_artifact_paths(project, "task-stale-restore")
        fresh_spec = json.loads(spec_path.read_text(encoding="utf-8"))
        assert fresh_spec["baseline_sha"] == new_baseline


def test_baseline_replan_allows_challenger_transition_after_failed_challenger_on_old_baseline(tmp_path: Path) -> None:
    """When a challenger failed terminally on an old baseline and the task advances to a new baseline,
    _baseline_proof must allow the new challenger to run against the new baseline's fresh plan
    instead of raising planning_transition_predecessor_unproven."""
    from stagemesh.spec_planning import planning_artifact_paths, planning_challenge_path

    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    fail_flag = tmp_path / "fail_challenger.flag"
    fail_flag.write_text("1", encoding="utf-8")
    stub_b = tmp_path / "prov_b_toggle.py"
    stub_b.write_text(
        "import json, pathlib, sys\n"
        f"flag = pathlib.Path({str(fail_flag)!r})\n"
        "text = sys.stdin.read()\n"
        "if flag.exists():\n"
        "    print('not json output')\n"
        "    sys.exit(0)\n"
        "out = {'verdict': 'accept', 'findings': [], 'decision_requests': [], 'required_decisions': []}\n"
        "print(json.dumps(out))\n",
        encoding="utf-8",
    )
    config_data = {
        "authorization": {"unattended_providers": ["alpha", "beta"]},
        "governance_profile": "governed-sdd",
        "github": {"owner": "acme", "repo": "demo"},
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "alpha",
            "challenger_provider": "beta",
            "approval_authority": {
                "version": 1,
                "authority_id": "project-owner:acme/demo",
                "approver_id": "github:tester",
            },
        },
        "providers": {
            "alpha": {"command": _cmd(stub_a)},
            "beta": {"command": _cmd(stub_b)},
        },
    }
    project, store, old_baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        contract_hash, contract_json = _create_task(store, project, "task-replan-fail-chal", old_baseline)
        cfg = load_config(project, detect_remote=False)
        with pytest.raises(PlanningExecutionError):
            ensure_executed_planning(
                store, project, "task-replan-fail-chal", contract_hash, contract_json, old_baseline, config=cfg,
            )
        # Challenger failed terminally on old_baseline; now heal challenger and advance baseline
        fail_flag.unlink()
        (project / "app.txt").write_text("VALUE=new_base_2\n", encoding="utf-8")
        _git(project, "add", "app.txt")
        _git(project, "commit", "-m", "advance baseline 2")
        new_baseline = _git(project, "rev-parse", "HEAD")
        store.conn.execute("UPDATE task_baselines SET baseline_sha=? WHERE task_id=?", (new_baseline, "task-replan-fail-chal"))
        store.conn.execute("UPDATE task_contracts SET baseline_sha=? WHERE task_id=?", (new_baseline, "task-replan-fail-chal"))
        store.conn.commit()

        ensure_executed_planning(
            store, project, "task-replan-fail-chal", contract_hash, contract_json, new_baseline, config=cfg,
        )
        spec_path, _ = planning_artifact_paths(project, "task-replan-fail-chal")
        assert json.loads(spec_path.read_text(encoding="utf-8"))["baseline_sha"] == new_baseline
        assert planning_challenge_path(project, "task-replan-fail-chal").is_file()


def test_contract_rebind_on_same_baseline_authorizes_fresh_planning_transition(tmp_path: Path) -> None:
    """After an audited contract rebind on the same baseline, ensure_executed_planning must retire the
    stale plan and authorize a fresh PLANNER + CHALLENGER transition instead of failing with
    planning_transition_authority_changed."""
    from stagemesh.recovery import rebind_contract
    from stagemesh.spec_planning import planning_artifact_paths, planning_challenge_path

    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    stub_b = _make_dual_role_stub(tmp_path, "prov_b", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha", "beta"]},
        "governance_profile": "governed-sdd",
        "github": {"owner": "acme", "repo": "demo"},
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "alpha",
            "challenger_provider": "beta",
            "approval_authority": {
                "version": 1,
                "authority_id": "project-owner:acme/demo",
                "approver_id": "github:tester",
            },
        },
        "providers": {
            "alpha": {"command": _cmd(stub_a)},
            "beta": {"command": _cmd(stub_b)},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        old_hash, old_json = _create_task(store, project, "task-contract-replan", baseline)
        cfg = load_config(project, detect_remote=False)
        ensure_executed_planning(store, project, "task-contract-replan", old_hash, old_json, baseline, config=cfg)

        # Update the explicit contract file and rebind via StageMesh's audited rebind_contract
        contract_path = project / ".stagemesh" / "contracts" / "task-contract-replan.json"
        updated = json.loads(contract_path.read_text(encoding="utf-8"))
        updated["objective"] = "Updated objective with refreshed spec pin"
        contract_path.write_text(json.dumps(updated), encoding="utf-8")
        rebound = rebind_contract(store, project, "task-contract-replan", force=True, reason="refresh spec pin")
        new_hash = rebound["new_digest"]
        new_json = rebound["new_canonical_json"]
        assert new_hash != old_hash

        ensure_executed_planning(store, project, "task-contract-replan", new_hash, new_json, baseline, config=cfg)
        spec_path, _ = planning_artifact_paths(project, "task-contract-replan")
        assert json.loads(spec_path.read_text(encoding="utf-8"))["contract_hash"] == new_hash
        assert planning_challenge_path(project, "task-contract-replan").is_file()

        # Later audited B->A and A->B rebinds must NOT invalidate the already-recorded CONTRACT_REPLAN receipt
        from stagemesh.provider_operations import _history

        store.add_audit_event(
            "task.contract_rebound",
            {"task_id": "task-contract-replan", "old_digest": new_hash, "new_digest": old_hash, "reason": "revert"},
        )
        store.add_audit_event(
            "task.contract_rebound",
            {"task_id": "task-contract-replan", "old_digest": old_hash, "new_digest": new_hash, "reason": "re-apply"},
        )
        records = _history(store)
        replan_intents = [
            row
            for row in records
            if row["event"] == "intent"
            and row["inputs"].get("task_id") == "task-contract-replan"
            and row["inputs"].get("authorization_digest") is not None
        ]
        assert len(replan_intents) == 2


def test_contract_replan_rejects_unaudited_change_after_historical_reversal(tmp_path: Path) -> None:
    """A historical A->B rebound followed by B->A must NOT authorize a later unaudited A->B change."""
    from stagemesh.planning_execution import PlanningExecutionError
    from stagemesh.recovery import rebind_contract

    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    stub_b = _make_dual_role_stub(tmp_path, "prov_b", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha", "beta"]},
        "governance_profile": "governed-sdd",
        "github": {"owner": "acme", "repo": "demo"},
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "alpha",
            "challenger_provider": "beta",
            "approval_authority": {
                "version": 1,
                "authority_id": "project-owner:acme/demo",
                "approver_id": "github:tester",
            },
        },
        "providers": {
            "alpha": {"command": _cmd(stub_a)},
            "beta": {"command": _cmd(stub_b)},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        hash_a, json_a = _create_task(store, project, "task-replan-tamper", baseline)
        cfg = load_config(project, detect_remote=False)
        contract_path = project / ".stagemesh" / "contracts" / "task-replan-tamper.json"
        original_contract = json.loads(contract_path.read_text(encoding="utf-8"))

        # Audited A->B, then audited B->A
        contract_b = {**original_contract, "objective": "Contract B"}
        contract_path.write_text(json.dumps(contract_b), encoding="utf-8")
        rebind_ab = rebind_contract(store, project, "task-replan-tamper", force=True, reason="A to B")
        hash_b, json_b = rebind_ab["new_digest"], rebind_ab["new_canonical_json"]

        contract_path.write_text(json.dumps(original_contract), encoding="utf-8")
        rebind_ba = rebind_contract(store, project, "task-replan-tamper", force=True, reason="B to A")
        assert rebind_ba["new_digest"] == hash_a

        # Plan on A
        ensure_executed_planning(store, project, "task-replan-tamper", hash_a, json_a, baseline, config=cfg)

        # Audited A->B + stale archive, then audited reversal B->A (without issuing a receipt on B)
        from stagemesh.spec_planning import freeze_planning_spec, planning_artifact_paths

        spec_path, _ = planning_artifact_paths(project, "task-replan-tamper")
        prior_spec_digest = freeze_planning_spec(json.loads(spec_path.read_text(encoding="utf-8"))).digest
        contract_path.write_text(json.dumps(contract_b), encoding="utf-8")
        rebind_contract(store, project, "task-replan-tamper", force=True, reason="Post-plan A to B")
        store.add_audit_event(
            "planning.stale_spec_archived",
            {
                "task_id": "task-replan-tamper",
                "artifact_digest": prior_spec_digest,
                "old_baseline": baseline,
                "new_baseline": baseline,
                "old_contract_digest": hash_a,
                "new_contract_digest": hash_b,
            },
        )
        contract_path.write_text(json.dumps(original_contract), encoding="utf-8")
        rebind_contract(store, project, "task-replan-tamper", force=True, reason="Post-plan B to A reversal")

        # Now simulate an UNAUDITED switch back to B (no new task.contract_rebound event after reversal)
        contract_path.write_text(json.dumps(contract_b), encoding="utf-8")
        store.conn.execute(
            "UPDATE task_contracts SET digest=?, canonical_json=? WHERE task_id=?",
            (hash_b, json_b, "task-replan-tamper"),
        )
        store.conn.commit()
        with pytest.raises(PlanningExecutionError, match="planning_transition_authority_changed"):
            ensure_executed_planning(store, project, "task-replan-tamper", hash_b, json_b, baseline, config=cfg)


def test_contract_replan_ignores_pre_predecessor_archive_on_valid_replan(tmp_path: Path) -> None:
    """An older A->B archive predating the predecessor intent must neither authorize an unaudited
    change nor mask a later valid audited A->B replan."""
    from stagemesh.recovery import rebind_contract
    from stagemesh.spec_planning import planning_artifact_paths

    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    stub_b = _make_dual_role_stub(tmp_path, "prov_b", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha", "beta"]},
        "governance_profile": "governed-sdd",
        "github": {"owner": "acme", "repo": "demo"},
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "alpha",
            "challenger_provider": "beta",
            "approval_authority": {
                "version": 1,
                "authority_id": "project-owner:acme/demo",
                "approver_id": "github:tester",
            },
        },
        "providers": {
            "alpha": {"command": _cmd(stub_a)},
            "beta": {"command": _cmd(stub_b)},
        },
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        hash_a, json_a = _create_task(store, project, "task-replan-history", baseline)
        cfg = load_config(project, detect_remote=False)
        contract_path = project / ".stagemesh" / "contracts" / "task-replan-history.json"
        original_contract = json.loads(contract_path.read_text(encoding="utf-8"))
        contract_b = {**original_contract, "objective": "Contract B"}

        # First cycle: A -> B (audited), then back to A (audited), then plan on A
        contract_path.write_text(json.dumps(contract_b), encoding="utf-8")
        rebind_ab = rebind_contract(store, project, "task-replan-history", force=True, reason="First A to B")
        hash_b, json_b = rebind_ab["new_digest"], rebind_ab["new_canonical_json"]
        contract_path.write_text(json.dumps(original_contract), encoding="utf-8")
        rebind_contract(store, project, "task-replan-history", force=True, reason="Revert B to A")

        ensure_executed_planning(store, project, "task-replan-history", hash_a, json_a, baseline, config=cfg)

        # Inject a premature matching archive AFTER planning on A but BEFORE the audited A->B rebind
        spec_path, _ = planning_artifact_paths(project, "task-replan-history")
        from stagemesh.spec_planning import freeze_planning_spec

        prior_spec_digest = freeze_planning_spec(json.loads(spec_path.read_text(encoding="utf-8"))).digest
        store.add_audit_event(
            "planning.stale_spec_archived",
            {
                "task_id": "task-replan-history",
                "artifact_digest": prior_spec_digest,
                "old_baseline": baseline,
                "new_baseline": baseline,
                "old_contract_digest": hash_a,
                "new_contract_digest": hash_b,
            },
        )

        # Now perform a fresh audited A->B rebind after planning on A; premature archive must NOT mask it
        contract_path.write_text(json.dumps(contract_b), encoding="utf-8")
        rebind_contract(store, project, "task-replan-history", force=True, reason="Second A to B")
        ensure_executed_planning(store, project, "task-replan-history", hash_b, json_b, baseline, config=cfg)
        assert json.loads(spec_path.read_text(encoding="utf-8"))["contract_hash"] == hash_b


def test_rebind_and_resume_do_not_revive_baseline_superseded_candidates(tmp_path: Path) -> None:
    """After advance_baseline supersedes prior candidates and resets a task to IMPLEMENT,
    rebind_contract must NOT revive the superseded candidate into VALIDATE, and resume_task
    must return a task whose candidate derives from a superseded candidate back to IMPLEMENT."""
    from stagemesh.domain import Stage
    from stagemesh.recovery import rebind_contract, resume_task

    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha"]},
        "providers": {"alpha": {"command": _cmd(stub_a)}},
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        _create_task(store, project, "task-superseded", baseline)
        old_sha = "1" * 40
        derived_sha = "2" * 40
        store.add_candidate("task-superseded", old_sha, "alpha", durable_handoff=True)
        store.advance_task("task-superseded", Stage.IMPLEMENT)
        store.add_audit_event(
            "task.baseline_advanced",
            {
                "task_id": "task-superseded",
                "old_baseline": "0" * 40,
                "new_baseline": baseline,
                "superseded_candidates": [old_sha],
            },
        )

        # 1. rebind_contract must keep task in IMPLEMENT (must NOT revive old_sha into VALIDATE)
        contract_path = project / ".stagemesh" / "contracts" / "task-superseded.json"
        updated = json.loads(contract_path.read_text(encoding="utf-8"))
        updated["objective"] = "Updated objective after baseline advance"
        contract_path.write_text(json.dumps(updated), encoding="utf-8")
        rebound = rebind_contract(store, project, "task-superseded", force=True, reason="refresh after baseline advance")
        assert rebound["stage"] == Stage.IMPLEMENT
        assert store.get_task("task-superseded")["stage"] == Stage.IMPLEMENT

        # 2. If a derived candidate from old_sha ended up in REVIEW, resume_task must return it to IMPLEMENT
        store.add_candidate("task-superseded", derived_sha, "alpha", durable_handoff=True)
        store.add_audit_event(
            "candidate.implementation_identity_derived",
            {
                "task_id": "task-superseded",
                "from_candidate": old_sha,
                "candidate_sha": derived_sha,
                "kind": "rebase",
                "command_digest": "3" * 64,
            },
        )
        store.advance_task("task-superseded", Stage.REVIEW)
        resumed = resume_task(store, "task-superseded")
        assert resumed["stage"] == Stage.IMPLEMENT
        assert store.get_task("task-superseded")["stage"] == Stage.IMPLEMENT

        # 3. Unchanged rebind_contract on a REVIEW task with a superseded-lineage candidate also resets to IMPLEMENT
        store.advance_task("task-superseded", Stage.REVIEW)
        rebound_repair = rebind_contract(store, project, "task-superseded", reason="repair superseded REVIEW stage")
        assert rebound_repair["stage"] == Stage.IMPLEMENT
        assert rebound_repair["stage_reset"] is True
        assert store.get_task("task-superseded")["stage"] == Stage.IMPLEMENT


def test_governed_candidate_with_superseded_legacy_ancestor_keeps_ancestor_excluded(tmp_path: Path) -> None:
    """A fresh governed candidate whose lineage passes through a pre-governed superseded ancestor
    must remain reviewable by an independent provider while still excluding both the legacy ancestor
    provider and the current governed implementer, and refusing review of the superseded candidate itself."""
    from stagemesh.domain import ExecutionKind, ExecutionStatus
    from stagemesh.provider_operations import (
        OperationInputs,
        OperationRefusal,
        bind_process,
        finish_attempt,
        reserve_attempt,
    )
    from stagemesh.review_identity import (
        command_snapshot,
        record_implementation_identity,
        require_independent_implementation_lineage,
    )

    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha"]},
        "providers": {"alpha": {"command": _cmd(stub_a)}},
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        contract_hash, _ = _create_task(store, project, "task-legacy-lineage", baseline)
        legacy_sha = "a" * 40
        fresh_sha = "b" * 40
        legacy_cmd = command_snapshot("legacy", ["legacy-cli"])
        fresh_cmd = command_snapshot("fresh", ["fresh-cli"])
        reviewer_cmd = command_snapshot("independent", ["independent-cli"])

        # 1. Pre-governed legacy execution (started well before governed IMPLEMENT began)
        legacy_exec = store.start_execution(task_id="task-legacy-lineage", claim_id=None, kind=ExecutionKind.IMPLEMENTATION, actor="legacy")
        store.conn.execute("UPDATE executions SET started_at=? WHERE id=?", (1000.0, legacy_exec))
        store.conn.commit()
        store.finish_execution(legacy_exec, ExecutionStatus.SUCCEEDED, legacy_sha)
        store.add_candidate("task-legacy-lineage", legacy_sha, "legacy", durable_handoff=True)
        record_implementation_identity(store, "task-legacy-lineage", legacy_sha, legacy_exec, legacy_cmd)

        # 2. Audited baseline advance supersedes legacy_sha
        store.add_audit_event(
            "task.baseline_advanced",
            {
                "task_id": "task-legacy-lineage",
                "old_baseline": "0" * 40,
                "new_baseline": baseline,
                "superseded_candidates": [legacy_sha],
            },
        )

        # 3. Governed IMPLEMENT execution referencing legacy_sha as parent produces fresh_sha
        inputs = OperationInputs(
            task_id="task-legacy-lineage",
            repository="acme/demo",
            baseline_sha=baseline,
            contract_digest=contract_hash,
            workload_digest=None,
            role="IMPLEMENT",
            candidate_sha=legacy_sha,
            plan_digest=None,
            challenge_digest=None,
            approval_digest=None,
        )
        receipt = reserve_attempt(store, inputs, claim_id=None, command=fresh_cmd)
        bind_process(store, receipt, pid=1234, process_create_time=2000.0, boot_id="boot", executable=str(tmp_path / "fresh.exe"))
        store.finish_execution(receipt.execution_id, ExecutionStatus.SUCCEEDED, fresh_sha)
        finish_attempt(store, receipt, ExecutionStatus.SUCCEEDED, candidate_sha=fresh_sha)
        store.add_candidate("task-legacy-lineage", fresh_sha, "fresh", durable_handoff=True)
        record_implementation_identity(store, "task-legacy-lineage", fresh_sha, receipt.execution_id, fresh_cmd)

        # Independent reviewer is allowed and BOTH legacy + fresh providers are recorded in lineage
        proof = require_independent_implementation_lineage(store, "task-legacy-lineage", fresh_sha, reviewer_cmd)
        assert proof["providers"] == ["fresh", "legacy"]

        # Legacy contributor and fresh implementer are BOTH still excluded
        for excluded in (legacy_cmd, fresh_cmd):
            with pytest.raises(OperationRefusal, match="operation_review_not_independent"):
                require_independent_implementation_lineage(store, "task-legacy-lineage", fresh_sha, excluded)

        # Superseded legacy candidate itself cannot be reviewed directly
        with pytest.raises(OperationRefusal, match="operation_review_identity_unverified"):
            require_independent_implementation_lineage(store, "task-legacy-lineage", legacy_sha, reviewer_cmd)


def test_governed_candidate_repair_accepts_bounded_recovery_round_allowance(tmp_path: Path) -> None:
    """A bounded recovery round (REPAIR_WORKTREE / SWITCH_PROVIDER) queued without a task_remediations
    row must authorize CANDIDATE_REPAIR when backed by a preceding remediation.recovery_round event,
    and fail closed when that round event is missing."""
    from stagemesh.domain import ExecutionStatus
    from stagemesh.provider_operations import (
        OperationInputs,
        OperationRefusal,
        _history,
        bind_process,
        finish_attempt,
        reserve_attempt,
    )
    from stagemesh.remediation_recovery import ROUND_EVENT
    from stagemesh.review_identity import command_snapshot

    log_file = tmp_path / "calls.jsonl"
    stub_a = _make_dual_role_stub(tmp_path, "prov_a", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha"]},
        "providers": {"alpha": {"command": _cmd(stub_a)}},
    }
    project, store, baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        contract_hash, _ = _create_task(store, project, "task-rec-round", baseline)
        first_sha = "c" * 40
        cmd = command_snapshot("alpha", ["alpha-cli"])

        # Initial governed IMPLEMENT succeeds with first_sha
        first_inputs = OperationInputs(
            task_id="task-rec-round",
            repository="acme/demo",
            baseline_sha=baseline,
            contract_digest=contract_hash,
            workload_digest=None,
            role="IMPLEMENT",
            candidate_sha=None,
            plan_digest=None,
            challenge_digest=None,
            approval_digest=None,
        )
        r1 = reserve_attempt(store, first_inputs, claim_id=None, command=cmd)
        bind_process(store, r1, pid=100, process_create_time=10.0, boot_id="boot", executable=str(tmp_path / "a.exe"))
        store.finish_execution(r1.execution_id, ExecutionStatus.SUCCEEDED, first_sha)
        finish_attempt(store, r1, ExecutionStatus.SUCCEEDED, candidate_sha=first_sha)
        store.add_candidate("task-rec-round", first_sha, "alpha", durable_handoff=True)

        # Case 1: task.remediation_queued with recovery_round=1 but NO preceding remediation.recovery_round -> refused
        bad_retry_id = store.add_audit_event(
            "task.remediation_queued",
            {
                "task_id": "task-rec-round",
                "candidate_sha": first_sha,
                "stage": "REVIEW",
                "finding_count": 1,
                "recovery_round": 1,
                "recovery_action": "REPAIR_WORKTREE",
            },
        )
        claim1 = store.acquire_claim("task-rec-round", "worker-1", 60.0)
        assert claim1 is not None
        store.conn.execute(
            "UPDATE retry_attempts SET state='CLAIMED', claim_id=? WHERE retry_event_id=?",
            (claim1, bad_retry_id),
        )
        store.conn.commit()
        repair_inputs = OperationInputs(
            task_id="task-rec-round",
            repository="acme/demo",
            baseline_sha=baseline,
            contract_digest=contract_hash,
            workload_digest=None,
            role="IMPLEMENT",
            candidate_sha=first_sha,
            plan_digest=None,
            challenge_digest=None,
            approval_digest=None,
        )
        with pytest.raises(OperationRefusal, match="operation_allowance_invalid"):
            reserve_attempt(store, repair_inputs, claim_id=claim1, command=cmd)
        store.conn.execute("UPDATE retry_attempts SET state='FAILED', claim_id=NULL WHERE retry_event_id=?", (bad_retry_id,))
        store.release_claim(claim1)

        # Case 2: Valid remediation.recovery_round followed by task.remediation_queued -> authorized & revalidates
        store.add_audit_event(
            ROUND_EVENT,
            {
                "task_id": "task-rec-round",
                "candidate_sha": first_sha,
                "stage": "REVIEW",
                "action": "REPAIR_WORKTREE",
                "cause": "remediation_exhausted",
                "round": 1,
            },
        )
        good_retry_id = store.add_audit_event(
            "task.remediation_queued",
            {
                "task_id": "task-rec-round",
                "candidate_sha": first_sha,
                "stage": "REVIEW",
                "finding_count": 1,
                "recovery_round": 1,
                "recovery_action": "REPAIR_WORKTREE",
            },
        )
        claim2 = store.acquire_claim("task-rec-round", "worker-1", 60.0)
        assert claim2 is not None
        store.conn.execute(
            "UPDATE retry_attempts SET state='CLAIMED', claim_id=? WHERE retry_event_id=?",
            (claim2, good_retry_id),
        )
        store.conn.commit()
        r2 = reserve_attempt(store, repair_inputs, claim_id=claim2, command=cmd)
        assert r2.execution_id is not None
        records = _history(store)
        authorized_intents = [
            row for row in records
            if row["event"] == "intent"
            and row["execution_id"] == r2.execution_id
            and row["inputs"].get("authorization_digest") is not None
        ]
        assert len(authorized_intents) == 1


def test_live_acceptance_qualifies_and_binds_configured_model_variants(tmp_path: Path) -> None:
    """run_live_provider_smoke must live-verify configured models and bind per-model command fingerprints
    so qualified model variants pass require_dispatch_readiness while unqualified models fail closed."""
    from stagemesh.provider_acceptance import (
        LIVE_PROVIDER_ACCEPTANCE_EVENT,
        PROVIDER_QUALIFICATION_COMMAND_CHANGED,
        _live_command_error,
        require_dispatch_readiness,
        run_live_provider_smoke,
    )
    from stagemesh.provider_operations import OperationRefusal

    log_file = tmp_path / "calls.jsonl"
    stub = _make_dual_role_stub(tmp_path, "prov_m", log_file)
    config_data = {
        "authorization": {"unattended_providers": ["alpha"]},
        "providers": {
            "alpha": {
                "command": _cmd(stub),
                "capabilities": ["REVIEW"],
                "models": ["good-model", "missing-model-1"],
                "model_flag": "--model",
            },
        },
    }
    project, store, _baseline = _init_repo(tmp_path, config_data)
    with closing(store):
        cfg = load_config(project, detect_remote=False)
        adapter = next(a for a in adapters_from_config(cfg, unattended=True) if a.name == "alpha")
        result = run_live_provider_smoke(adapter, timeout_seconds=30.0)
        assert result.status == "PASS"
        assert "good-model" in result.model_command_fingerprints.get("review", {})
        assert "missing-model-1" not in result.model_command_fingerprints.get("review", {})

        payload = result.to_payload()
        store.add_audit_event(LIVE_PROVIDER_ACCEPTANCE_EVENT, payload)

        good_variant = adapter.with_model("good-model", "review")
        bad_variant = adapter.with_model("missing-model-1", "review")
        assert _live_command_error(payload, good_variant, "alpha", "review") is None
        readiness = require_dispatch_readiness(store, "alpha", "review", adapter=good_variant)
        assert readiness["status"] == "PASS"

        assert _live_command_error(payload, bad_variant, "alpha", "review") is not None
        with pytest.raises(OperationRefusal, match=PROVIDER_QUALIFICATION_COMMAND_CHANGED):
            require_dispatch_readiness(store, "alpha", "review", adapter=bad_variant)


def test_unmodeled_historic_normal_review_refreshes_once_for_same_provider_model_adverse(tmp_path: Path) -> None:
    """When an existing candidate has only a historic unmodeled NORMAL review and same-provider
    model independence is later enabled with >=2 distinct live-qualified models (and no cross-provider
    ADVERSE reviewer is eligible), Reviewer refreshes NORMAL once with a model-bound receipt
    (preserving the historic receipt and candidate) and then completes ADVERSE with a distinct model.
    With only 1 model, it must still fail closed without refreshing."""
    from stagemesh.provider_acceptance import LIVE_PROVIDER_ACCEPTANCE_EVENT, run_live_provider_smoke
    from stagemesh.provider_operations import recovery_problem
    from stagemesh.provider_review_operations import MODEL_REFRESH_REASON, review_authorizations
    from stagemesh.review import AdverseReviewPolicy, adverse_gate

    log_file = tmp_path / "calls.jsonl"
    impl_stub = _make_dual_role_stub(tmp_path, "prov_impl", log_file)
    rev_stub = _make_dual_role_stub(tmp_path, "prov_rev", log_file)

    # Phase 1: Legacy config (no model routing, no same-provider model independence) -> produces unmodeled NORMAL receipt.
    legacy_cfg_data = {
        "authorization": {"unattended_providers": ["beta", "alpha"]},
        "routing": {
            "require_independent_review": True,
            "pools": {"IMPLEMENT": ["beta"], "REVIEW": ["alpha"]},
        },
        "providers": {
            "beta": {"command": _cmd(impl_stub), "capabilities": ["IMPLEMENT"]},
            "alpha": {"command": _cmd(rev_stub), "capabilities": ["REVIEW"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, legacy_cfg_data)
    with closing(store):
        task_id = "task-refresh-normal"
        _create_task(store, project, task_id, baseline)
        cfg1 = load_config(project, detect_remote=False)
        adapters1 = adapters_from_config(cfg1, unattended=True)

        pool_legacy = ProviderPool(
            adapters1,
            configured_stage_pools(cfg1, adapters1),
            project=project,
            require_independent=True,
            log=ProviderLog(echo=False),
        )
        impl_res = PooledExecutor(pool_legacy).run(store, task_id, None, project)
        assert impl_res.status is ExecutionStatus.SUCCEEDED and impl_res.candidate_sha is not None
        candidate_sha = impl_res.candidate_sha

        # Run historic unmodeled NORMAL review with alpha.
        runner_legacy = Reviewer(
            review_pool=pool_legacy,
            require_independent=True,
            separate_roles=True,
            adverse_policy=AdverseReviewPolicy(),
        )
        status1 = runner_legacy.review(store, task_id, candidate_sha, project)
        assert status1 == EvidenceStatus.PASSED
        bound = contract_for_candidate(store, task_id, candidate_sha, project)
        historic_reviews = store.bound_evidence_payloads(task_id, candidate_sha, EvidenceKind.REVIEW, bound.digest)
        assert len(historic_reviews) == 1
        assert historic_reviews[0]["review_role"] == "normal"
        assert "verified_effective_model" not in historic_reviews[0]["review_roles"]["normal"]

        # Phase 2A (Negative / TEST D): Enable policy with ONLY 1 model on alpha -> must NOT refresh; must fail closed.
        cfg_one_model = {
            "authorization": {"unattended_providers": ["beta", "alpha"]},
            "routing": {
                "require_independent_review": True,
                "allow_same_provider_model_independence": True,
                "pools": {"IMPLEMENT": ["beta"], "REVIEW": ["alpha"]},
            },
            "providers": {
                "beta": {"command": _cmd(impl_stub), "capabilities": ["IMPLEMENT"]},
                "alpha": {
                    "command": _cmd(rev_stub),
                    "capabilities": ["REVIEW"],
                    "models": ["model-a"],
                    "model_flag": "--model",
                },
            },
        }
        (project / ".stagemesh" / "config.json").write_text(json.dumps(cfg_one_model, indent=2), encoding="utf-8")
        cfg_1m = load_config(project, detect_remote=False)
        adapters_1m = adapters_from_config(cfg_1m, unattended=True)
        alpha_1m = next(a for a in adapters_1m if a.name == "alpha")
        res_1m = run_live_provider_smoke(alpha_1m, timeout_seconds=30.0)
        assert res_1m.status == "PASS"
        store.add_audit_event(LIVE_PROVIDER_ACCEPTANCE_EVENT, res_1m.to_payload())

        pool_1m = ProviderPool(
            adapters_1m,
            configured_stage_pools(cfg_1m, adapters_1m),
            project=project,
            require_independent=True,
            log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        runner_1m = Reviewer(
            review_pool=pool_1m,
            require_independent=True,
            separate_roles=True,
            adverse_policy=AdverseReviewPolicy(),
        )
        status_1m = runner_1m.review(store, task_id, candidate_sha, project)
        assert status_1m == EvidenceStatus.CAPACITY
        assert not [r for r in review_authorizations(store) if r.get("reason") == MODEL_REFRESH_REASON]

        # Phase 2B (Positive): Configure role_models where REVIEW_NORMAL lists ["model-b", "model-a"]
        # and REVIEW_ADVERSE has ONLY ["model-b"] -> Tick 1 must exclude sole ADVERSE model "model-b"
        # and refresh NORMAL with "model-a", so Tick 2 passes ADVERSE with "model-b"!
        cfg_two_models = {
            "authorization": {"unattended_providers": ["beta", "alpha"]},
            "routing": {
                "require_independent_review": True,
                "allow_same_provider_model_independence": True,
                "pools": {"IMPLEMENT": ["beta"], "REVIEW": ["alpha"]},
            },
            "providers": {
                "beta": {"command": _cmd(impl_stub), "capabilities": ["IMPLEMENT"]},
                "alpha": {
                    "command": _cmd(rev_stub),
                    "capabilities": ["REVIEW"],
                    "models": ["model-b", "model-a"],
                    "role_models": {
                        "REVIEW": ["model-b", "model-a"],
                        "REVIEW_ADVERSE": ["model-b"],
                    },
                    "model_flag": "--model",
                },
            },
        }
        (project / ".stagemesh" / "config.json").write_text(json.dumps(cfg_two_models, indent=2), encoding="utf-8")
        cfg_2m = load_config(project, detect_remote=False)
        adapters_2m = adapters_from_config(cfg_2m, unattended=True)
        alpha_2m = next(a for a in adapters_2m if a.name == "alpha")
        res_2m = run_live_provider_smoke(alpha_2m, timeout_seconds=30.0)
        assert res_2m.status == "PASS"
        store.add_audit_event(LIVE_PROVIDER_ACCEPTANCE_EVENT, res_2m.to_payload())

        pool_2m = ProviderPool(
            adapters_2m,
            configured_stage_pools(cfg_2m, adapters_2m),
            project=project,
            require_independent=True,
            log=ProviderLog(echo=False),
            allow_same_provider_model_independence=True,
        )
        runner_2m = Reviewer(
            review_pool=pool_2m,
            require_independent=True,
            separate_roles=True,
            adverse_policy=AdverseReviewPolicy(),
        )
        # Tick 1: fresh model-bound NORMAL review on the preserved candidate.
        status_refresh = runner_2m.review(store, task_id, candidate_sha, project)
        assert status_refresh == EvidenceStatus.PASSED

        # Tick 2: separate ADVERSE review with distinct verified model.
        status_adverse = runner_2m.review(store, task_id, candidate_sha, project)
        assert status_adverse == EvidenceStatus.PASSED

        # Verify historic unmodeled NORMAL receipt is still preserved, fresh NORMAL + ADVERSE have distinct models,
        # adverse_gate passes, and full operation ledger replay is clean.
        all_reviews = store.bound_evidence_payloads(task_id, candidate_sha, EvidenceKind.REVIEW, bound.digest)
        normal_receipts = [p for p in all_reviews if p.get("review_role") == "normal"]
        adverse_receipts = [p for p in all_reviews if p.get("review_role") == "adverse" and p.get("review_verdict") == "PASS"]
        assert len(normal_receipts) == 2
        assert "verified_effective_model" not in normal_receipts[0]["review_roles"]["normal"]
        assert normal_receipts[1]["review_roles"]["normal"]["verified_effective_model"] == "model-a"
        assert len(adverse_receipts) == 1
        assert adverse_receipts[0]["adverse_role_independence_basis"] == "same_provider_distinct_verified_model"
        assert adverse_receipts[0]["review_roles"]["normal"]["verified_effective_model"] == "model-a"
        assert adverse_receipts[0]["review_roles"]["adverse"]["verified_effective_model"] == "model-b"

        gate = adverse_gate(store, task_id, candidate_sha, bound.digest, runner_2m.adverse_policy)
        assert gate.allowed is True, gate.reasons
        assert recovery_problem(store, task_id=task_id) is None


def test_review_model_identity_refresh_operation_is_single_use_and_replays_cleanly(tmp_path: Path) -> None:
    """Governed provider_operations REVIEW_NORMAL allows at most one REVIEW_MODEL_IDENTITY_REFRESH
    when only unmodeled NORMAL evidence exists, refuses without the explicit flag, refuses chaining
    off a prior refresh, and replays cleanly via recovery_problem."""
    from stagemesh.provider_operations import OperationInputs, OperationRefusal, finish_attempt, recovery_problem, reserve_attempt
    from stagemesh.provider_review_operations import (
        MODEL_REFRESH_REASON,
        enter_review,
        leave_review,
        review_authorizations,
    )
    from stagemesh.review import AdverseReviewPolicy

    log_file = tmp_path / "calls.jsonl"
    impl_stub = _make_dual_role_stub(tmp_path, "prov_impl", log_file)
    rev_stub = _make_dual_role_stub(tmp_path, "prov_rev", log_file)
    cfg_data = {
        "authorization": {"unattended_providers": ["beta", "alpha"]},
        "routing": {
            "require_independent_review": True,
            "pools": {"IMPLEMENT": ["beta"], "REVIEW": ["alpha"]},
        },
        "providers": {
            "beta": {"command": _cmd(impl_stub), "capabilities": ["IMPLEMENT"]},
            "alpha": {"command": _cmd(rev_stub), "capabilities": ["REVIEW"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, cfg_data)
    with closing(store):
        task_id = "task-refresh-op"
        _create_task(store, project, task_id, baseline)
        cfg = load_config(project, detect_remote=False)
        adapters = adapters_from_config(cfg, unattended=True)
        pool = ProviderPool(
            adapters,
            configured_stage_pools(cfg, adapters),
            project=project,
            require_independent=True,
            log=ProviderLog(echo=False),
        )
        impl_res = PooledExecutor(pool).run(store, task_id, None, project)
        assert impl_res.status is ExecutionStatus.SUCCEEDED and impl_res.candidate_sha is not None
        candidate_sha = impl_res.candidate_sha
        runner = Reviewer(review_pool=pool, require_independent=True, separate_roles=True, adverse_policy=AdverseReviewPolicy())
        assert runner.review(store, task_id, candidate_sha, project) == EvidenceStatus.PASSED
        bound = contract_for_candidate(store, task_id, candidate_sha, project)

        alpha = next(a for a in adapters if a.name == "alpha")
        rev_cmd = alpha.review_command_identity()
        pinned_cmd = alpha.with_model("model-a", "review").review_command_identity()
        gov_inputs = OperationInputs(
            task_id=task_id,
            repository="acme/demo",
            baseline_sha=baseline,
            contract_digest=bound.digest,
            workload_digest=None,
            role="REVIEW_NORMAL",
            candidate_sha=candidate_sha,
            plan_digest=None,
            challenge_digest=None,
            approval_digest=None,
        )
        r_hist = reserve_attempt(store, gov_inputs, claim_id=None, command=rev_cmd)
        finish_attempt(store, r_hist, ExecutionStatus.SUCCEEDED, candidate_sha=candidate_sha)
        with pytest.raises(OperationRefusal, match="operation_completed"):
            reserve_attempt(store, gov_inputs, claim_id=None, command=pinned_cmd)

        tok = enter_review(store, project, task_id, candidate_sha, "normal", refresh_model_identity=True)
        try:
            # Refused while allow_same_provider_model_independence is disabled in config.
            with pytest.raises(OperationRefusal, match="operation_input_authorization_required"):
                reserve_attempt(store, gov_inputs, claim_id=None, command=pinned_cmd)

            # Enable allow_same_provider_model_independence in project config.
            cfg_enabled = {
                **cfg_data,
                "routing": {**cfg_data["routing"], "allow_same_provider_model_independence": True},
            }
            (project / ".stagemesh" / "config.json").write_text(json.dumps(cfg_enabled, indent=2), encoding="utf-8")

            # Still refused when command lacks a requested_model pin.
            with pytest.raises(OperationRefusal, match="operation_input_authorization_required"):
                reserve_attempt(store, gov_inputs, claim_id=None, command=rev_cmd)

            # Authorized once with a model-pinned command and bound to the exact predecessor evidence ID.
            r_ref = reserve_attempt(store, gov_inputs, claim_id=None, command=pinned_cmd)
            finish_attempt(store, r_ref, ExecutionStatus.SUCCEEDED, candidate_sha=candidate_sha)
            refresh_receipts = [r for r in review_authorizations(store) if r.get("reason") == MODEL_REFRESH_REASON]
            assert len(refresh_receipts) == 1
            assert refresh_receipts[0]["predecessor_evidence_id"]
            assert recovery_problem(store, task_id=task_id) is None

            # Chaining a second refresh off the refreshed operation is refused (single-use).
            with pytest.raises(OperationRefusal, match="operation_input_authorization_required"):
                reserve_attempt(store, gov_inputs, claim_id=None, command=pinned_cmd)
        finally:
            leave_review(tok)


def test_rebased_candidate_preserves_accountable_approval_and_authorizes_review_transition(tmp_path: Path) -> None:
    """An audited StageMesh integration.rebased candidate onto a Git descendant of the approved baseline
    must satisfy _binding_baseline_matches_or_rebased and authorize REVIEW_NORMAL via single-use
    REVIEW_CANDIDATE_REBASED, while un-audited or diverged baselines still fail closed."""
    from stagemesh.provider_operations import OperationInputs, OperationRefusal, finish_attempt, recovery_problem, reserve_attempt
    from stagemesh.provider_review_operations import REBASED_REVIEW_REASON, review_authorizations
    from stagemesh.review_identity import record_implementation_derivation
    from stagemesh.spec_planning import _binding_baseline_matches_or_rebased

    log_file = tmp_path / "calls.jsonl"
    impl_stub = _make_dual_role_stub(tmp_path, "prov_impl", log_file)
    rev_stub = _make_dual_role_stub(tmp_path, "prov_rev", log_file)
    cfg_data = {
        "authorization": {"unattended_providers": ["beta", "alpha"]},
        "routing": {
            "require_independent_review": True,
            "pools": {"IMPLEMENT": ["beta"], "REVIEW": ["alpha"]},
        },
        "providers": {
            "beta": {"command": _cmd(impl_stub), "capabilities": ["IMPLEMENT"]},
            "alpha": {"command": _cmd(rev_stub), "capabilities": ["REVIEW"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, cfg_data)
    with closing(store):
        task_id = "task-rebased-review"
        _create_task(store, project, task_id, baseline)
        cfg = load_config(project, detect_remote=False)
        adapters = adapters_from_config(cfg, unattended=True)
        pool = ProviderPool(
            adapters,
            configured_stage_pools(cfg, adapters),
            project=project,
            require_independent=True,
            log=ProviderLog(echo=False),
        )
        impl_res = PooledExecutor(pool).run(store, task_id, None, project)
        assert impl_res.status is ExecutionStatus.SUCCEEDED and impl_res.candidate_sha is not None
        orig_sha = impl_res.candidate_sha
        bound = contract_for_candidate(store, task_id, orig_sha, project)

        # Advance main by one unrelated commit (descendant of baseline) and record an audited rebase.
        (project / "unrelated.txt").write_text("docs update\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(project), "add", "unrelated.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(project), "commit", "-m", "unrelated main advance"], check=True, capture_output=True)
        new_main = subprocess.run(["git", "-C", str(project), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        rebased_sha = "a" * 40
        store.add_candidate(task_id, rebased_sha, "beta", durable_handoff=True)
        store.bind_contract(task_id, rebased_sha, new_main, bound.version, bound.digest, bound.canonical_json)

        # Negative 1: Before integration.rebased is recorded, baseline mismatch fails closed.
        rebased_binding = store.contract_binding(task_id, rebased_sha)
        assert rebased_binding is not None
        assert _binding_baseline_matches_or_rebased(store, project, task_id, rebased_sha, bound.digest, baseline, rebased_binding) is False

        # Negative 2: REVIEW_NORMAL on un-audited candidate is refused.
        alpha = next(a for a in adapters if a.name == "alpha")
        rev_cmd = alpha.review_command_identity()
        base_inputs = OperationInputs(
            task_id=task_id,
            repository="acme/demo",
            baseline_sha=baseline,
            contract_digest=bound.digest,
            workload_digest=None,
            role="REVIEW_NORMAL",
            candidate_sha=orig_sha,
            plan_digest=None,
            challenge_digest=None,
            approval_digest=None,
        )
        r_orig = reserve_attempt(store, base_inputs, claim_id=None, command=rev_cmd)
        finish_attempt(store, r_orig, ExecutionStatus.SUCCEEDED, candidate_sha=orig_sha)
        rebased_inputs = OperationInputs(
            task_id=task_id,
            repository="acme/demo",
            baseline_sha=baseline,
            contract_digest=bound.digest,
            workload_digest=None,
            role="REVIEW_NORMAL",
            candidate_sha=rebased_sha,
            plan_digest=None,
            challenge_digest=None,
            approval_digest=None,
        )
        with pytest.raises(OperationRefusal, match="operation_input_authorization_required"):
            reserve_attempt(store, rebased_inputs, claim_id=None, command=rev_cmd)

        # Positive: Record audited integration.rebased + derivation -> both approval check and REVIEW_NORMAL succeed.
        record_implementation_derivation(store, task_id, orig_sha, rebased_sha, "rebase")
        store.add_audit_event(
            "integration.rebased",
            {"task_id": task_id, "from_candidate": orig_sha, "candidate_sha": rebased_sha, "onto": new_main, "ref": "refs/heads/wave/staging"},
        )
        assert _binding_baseline_matches_or_rebased(store, project, task_id, rebased_sha, bound.digest, baseline, rebased_binding) is True
        r_rebased = reserve_attempt(store, rebased_inputs, claim_id=None, command=rev_cmd)
        finish_attempt(store, r_rebased, ExecutionStatus.SUCCEEDED, candidate_sha=rebased_sha)
        rebased_receipts = [r for r in review_authorizations(store) if r.get("reason") == REBASED_REVIEW_REASON]
        assert len(rebased_receipts) == 1
        assert recovery_problem(store, task_id=task_id) is None

        # Negative 3: A real diverged (non-ancestor) Git commit still fails closed even with an integration.rebased event.
        tree_sha = subprocess.run(
            ["git", "-C", str(project), "rev-parse", "HEAD^{tree}"], check=True, capture_output=True, text=True,
        ).stdout.strip()
        diverged_base = subprocess.run(
            ["git", "-C", str(project), "commit-tree", tree_sha, "-m", "orphan diverged baseline"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        diverged_sha = "b" * 40
        store.add_candidate(task_id, diverged_sha, "beta", durable_handoff=True)
        store.bind_contract(task_id, diverged_sha, diverged_base, bound.version, bound.digest, bound.canonical_json)
        record_implementation_derivation(store, task_id, rebased_sha, diverged_sha, "rebase")
        store.add_audit_event(
            "integration.rebased",
            {"task_id": task_id, "from_candidate": rebased_sha, "candidate_sha": diverged_sha, "onto": diverged_base, "ref": "refs/heads/wave/staging"},
        )
        diverged_binding = store.contract_binding(task_id, diverged_sha)
        assert diverged_binding is not None
        assert _binding_baseline_matches_or_rebased(store, project, task_id, diverged_sha, bound.digest, baseline, diverged_binding) is False


def test_candidate_repair_on_rebased_candidate_and_codex_cli_stderr_model_extraction(tmp_path: Path) -> None:
    """1) IMPLEMENT CANDIDATE_REPAIR on a StageMesh-rebased candidate succeeds and replays cleanly.
    2) extract_verified_effective_model extracts bounded Codex CLI startup headers on stderr,
    while rejecting spoofed transcript lines, model_not_found errors, and stdout/stderr conflicts."""
    from stagemesh.provider_models import extract_verified_effective_model
    from stagemesh.provider_operations import OperationInputs, finish_attempt, recovery_problem, reserve_attempt

    # Part 1: Codex CLI stderr header extraction (positive + negative)
    valid_stderr = (
        "OpenAI Codex v0.178.0\n"
        "--------\n"
        "workdir: C:\\repo\n"
        "model: gpt-6.2-sol\n"
        "provider: openai\n"
        "approval: on-request\n"
        "session id: 01a27ff4-bb59-7e21-b1bd-6c2e7387748e\n"
        "--------\n"
        "user\n"
        "model: fake-model\n"
    )
    assert extract_verified_effective_model('{"verdict":"PASS","findings":[]}', valid_stderr) == "gpt-6.2-sol"
    # Spoofed header after transcript marker must be ignored.
    spoofed_stderr = "user\n" + valid_stderr
    assert extract_verified_effective_model('{"verdict":"PASS","findings":[]}', spoofed_stderr) is None
    # Error marker must fail closed.
    assert extract_verified_effective_model("OK", valid_stderr + "\nmodel_not_found\n") is None
    # Conflict between stdout telemetry and stderr header must fail closed.
    stdout_other = '{"type":"result","model":"gpt-6.2-astra","usage":{"input_tokens":10,"output_tokens":5}}'
    assert extract_verified_effective_model(stdout_other, valid_stderr) is None

    # Part 2: IMPLEMENT CANDIDATE_REPAIR on a StageMesh-rebased candidate
    log_file = tmp_path / "calls.jsonl"
    impl_stub = _make_dual_role_stub(tmp_path, "prov_impl", log_file)
    cfg_data = {
        "authorization": {"unattended_providers": ["beta"]},
        "providers": {"beta": {"command": _cmd(impl_stub), "capabilities": ["IMPLEMENT"]}},
    }
    project, store, baseline = _init_repo(tmp_path, cfg_data)
    with closing(store):
        task_id = "task-rebased-impl-repair"
        contract_hash, _ = _create_task(store, project, task_id, baseline)
        cfg = load_config(project, detect_remote=False)
        beta = next(a for a in adapters_from_config(cfg, unattended=True) if a.name == "beta")
        from stagemesh.review_identity import command_snapshot
        impl_cmd = command_snapshot("beta", beta.command_for("code"))
        orig_sha = "1" * 40
        rebased_sha = "2" * 40
        fixed_sha = "3" * 40
        claim1 = store.acquire_claim(task_id, "worker-1", 60.0)
        assert claim1 is not None
        init_inputs = OperationInputs(
            task_id=task_id, repository="acme/demo", baseline_sha=baseline,
            contract_digest=contract_hash, workload_digest=None, role="IMPLEMENT",
            candidate_sha=None, plan_digest=None, challenge_digest=None, approval_digest=None,
        )
        r1 = reserve_attempt(store, init_inputs, claim_id=claim1, command=impl_cmd)
        finish_attempt(store, r1, ExecutionStatus.SUCCEEDED, candidate_sha=orig_sha)
        store.add_candidate(task_id, orig_sha, "beta", durable_handoff=True)
        store.release_claim(claim1)

        # Advance main by one unrelated commit so rebased_sha & fixed_sha live on descendant new_main
        (project / "main_advance.txt").write_text("unrelated\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(project), "add", "main_advance.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(project), "commit", "-m", "main advance"], check=True, capture_output=True)
        new_main = subprocess.run(["git", "-C", str(project), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        bound_task = store.task_contract(task_id)
        assert bound_task is not None
        store.bind_contract(task_id, orig_sha, baseline, int(bound_task["version"]), contract_hash, str(bound_task["canonical_json"]))

        # Record audited rebase from orig_sha -> rebased_sha onto new_main
        store.add_candidate(task_id, rebased_sha, "beta", durable_handoff=True)
        store.bind_contract(task_id, rebased_sha, new_main, int(bound_task["version"]), contract_hash, str(bound_task["canonical_json"]))
        store.add_audit_event(
            "candidate.implementation_identity_derived",
            {"task_id": task_id, "from_candidate": orig_sha, "candidate_sha": rebased_sha, "kind": "rebase", "command_digest": impl_cmd["command_digest"]},
        )
        store.add_audit_event(
            "integration.rebased",
            {"task_id": task_id, "from_candidate": orig_sha, "candidate_sha": rebased_sha, "onto": new_main, "ref": "refs/heads/wave/staging"},
        )
        # Queue remediation against rebased_sha
        rem_id = store.add_task_remediation(task_id, "REVIEW", rebased_sha)
        retry_id = store.add_audit_event(
            "task.remediation_queued",
            {"task_id": task_id, "candidate_sha": rebased_sha, "stage": "REVIEW", "budget_epoch": 0, "remediation_id": rem_id, "finding_count": 1},
        )
        store.conn.execute("UPDATE task_remediations SET retry_event_id=? WHERE id=?", (retry_id, rem_id))
        claim2 = store.acquire_claim(task_id, "worker-1", 60.0)
        assert claim2 is not None
        store.conn.execute("UPDATE retry_attempts SET state='CLAIMED', claim_id=? WHERE retry_event_id=?", (claim2, retry_id))
        store.conn.commit()

        repair_inputs = OperationInputs(
            task_id=task_id, repository="acme/demo", baseline_sha=baseline,
            contract_digest=contract_hash, workload_digest=None, role="IMPLEMENT",
            candidate_sha=rebased_sha, plan_digest=None, challenge_digest=None, approval_digest=None,
        )
        r2 = reserve_attempt(store, repair_inputs, claim_id=claim2, command=impl_cmd)
        finish_attempt(store, r2, ExecutionStatus.SUCCEEDED, candidate_sha=fixed_sha)
        store.add_candidate(task_id, fixed_sha, "beta", durable_handoff=True)
        store.bind_contract(task_id, fixed_sha, new_main, int(bound_task["version"]), contract_hash, str(bound_task["canonical_json"]))
        assert recovery_problem(store, task_id=task_id) is None

        from stagemesh.spec_planning import _binding_baseline_matches_or_rebased
        fixed_binding = store.contract_binding(task_id, fixed_sha)
        assert fixed_binding is not None
        assert _binding_baseline_matches_or_rebased(store, project, task_id, fixed_sha, contract_hash, baseline, fixed_binding) is True


def test_plugin_provider_model_discovery_and_attestation_without_core_edits(monkeypatch) -> None:
    """An independently registered stagemesh.providers entry-point plugin participates in model
    discovery, effective-model attestation, and same-provider distinct-model independence without
    editing any StageMesh core module.
    """
    from stagemesh import provider_catalog

    def _synth_discover(command, timeout_seconds):
        return {
            "provider": "acme_synth",
            "status": "DISCOVERED",
            "source": "plugin:acme_synth",
            "available_models": ["synth-alpha-1", "synth-beta-2"],
            "checked_at": 1234.5,
        }

    def _synth_parse_effective(_stdout: str, stderr: str) -> tuple[str | None, bool]:
        if "ACME_MODEL_DENIED" in stderr:
            return None, True
        for line in stderr.splitlines():
            if line.startswith("ACME_EFFECTIVE_MODEL="):
                return line.split("=", 1)[1].strip(), False
        return None, False

    class _FakeEntryPoint:
        def __init__(self, name: str, payload: object) -> None:
            self.name = name
            self._payload = payload

        def load(self) -> object:
            return self._payload

    plugin_dict = {
        "name": "acme_synth",
        "executable": "acme-synth",
        "command": "acme-synth run",
        "capabilities": ("IMPLEMENT", "REVIEW"),
        "discover_models": _synth_discover,
        "parse_effective_model": _synth_parse_effective,
    }
    ep = _FakeEntryPoint("acme_synth", lambda: plugin_dict)

    class _FakeEntryPoints:
        def select(self, *, group: str):
            return [ep] if group == provider_catalog.PROVIDER_PLUGIN_GROUP else []

    monkeypatch.setattr(provider_catalog.metadata, "entry_points", lambda: _FakeEntryPoints())
    provider_catalog._provider_plugins.cache_clear()
    try:
        defn = provider_catalog.catalog_definition("acme_synth")
        assert defn is not None
        assert defn.discover_models is _synth_discover
        assert defn.parse_effective_model is _synth_parse_effective

        discovered = discover_provider_models("acme_synth")
        assert discovered["status"] == "DISCOVERED"
        assert discovered["available_models"] == ["synth-alpha-1", "synth-beta-2"]

        assert extract_verified_effective_model(
            '{"verdict":"PASS","findings":[]}',
            "ACME_EFFECTIVE_MODEL=synth-alpha-1\n",
            provider="acme_synth",
        ) == "synth-alpha-1"
        assert extract_verified_effective_model(
            '{"verdict":"PASS","findings":[]}',
            "ACME_EFFECTIVE_MODEL=synth-alpha-1\nACME_MODEL_DENIED\n",
            provider="acme_synth",
        ) is None
        assert extract_verified_effective_model(
            '{"type":"result","usage":{"model":"synth-beta-2"},"provenance":"provider"}',
            "ACME_EFFECTIVE_MODEL=synth-alpha-1\n",
            provider="acme_synth",
        ) is None

        ok, reason = models_are_distinct(
            "synth-alpha-1",
            "synth-alpha-1",
            "synth-beta-2",
            "synth-beta-2",
            authorized_models=("synth-alpha-1", "synth-beta-2"),
        )
        assert ok is True and reason == "distinct_verified_models"

        bad, bad_reason = models_are_distinct(
            "synth-alpha-1",
            "synth-alpha-1",
            "synth-alpha-1:latest",
            "synth-alpha-1:latest",
            authorized_models=("synth-alpha-1", "synth-beta-2"),
        )
        assert bad is False and bad_reason == "model_alias_collision"
    finally:
        provider_catalog._provider_plugins.cache_clear()


def test_provider_models_and_core_routing_do_not_hardcode_bundled_provider_dispatch() -> None:
    """Architecture invariant: provider_models discovery and effective-model extraction must
    dispatch through ProviderDefinition adapter hooks rather than hardcoding bundled provider names.
    """
    import ast
    import inspect
    from stagemesh import provider_catalog, provider_models

    bundled = frozenset(item.name.casefold() for item in provider_catalog.PROVIDER_CATALOG)
    assert bundled >= {"codex", "claude", "grok", "agy"}

    for fn in (
        provider_models.discover_provider_models,
        provider_models.extract_verified_effective_model,
        provider_models._run_adapter_effective_model_parsers,
    ):
        tree = ast.parse(inspect.getsource(fn))
        literals = {
            node.value.casefold()
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        assert not (literals & bundled), f"{fn.__name__} hardcodes bundled provider names: {literals & bundled}"

    # Backward-compatible defaults on ProviderDefinition
    legacy = provider_catalog.ProviderDefinition(
        "custom", "custom", "custom run", "custom", "STAGEMESH_CUSTOM_CMD", 10, 10
    )
    assert legacy.discover_models is None
    assert legacy.parse_effective_model is None


def test_adapter_effective_model_hooks_cannot_weaken_attestation(monkeypatch) -> None:
    """A plugin hook is scoped to its own provider, faults fail closed, and Codex denial markers cannot be bypassed."""
    import inspect

    from stagemesh import provider_catalog

    def plugin_parse(_stdout: str, stderr: str):
        return "plugin-model-1", False

    def raising_parse(_stdout: str, _stderr: str):
        raise RuntimeError("boom")

    def int_model_parse(_stdout: str, _stderr: str):
        return 7, False

    entries = {
        "acme_ok": {"name": "acme_ok", "executable": "acme-ok", "command": "acme-ok run", "parse_effective_model": plugin_parse},
        "acme_raise": {"name": "acme_raise", "executable": "acme-r", "command": "acme-r run", "parse_effective_model": raising_parse},
        "acme_int": {"name": "acme_int", "executable": "acme-i", "command": "acme-i run", "parse_effective_model": int_model_parse},
    }

    class _EP:
        def __init__(self, name):
            self.name = name

        def load(self):
            return entries[self.name]

    class _EPs:
        def select(self, *, group: str):
            return [_EP(n) for n in entries] if group == provider_catalog.PROVIDER_PLUGIN_GROUP else []

    monkeypatch.setattr(provider_catalog.metadata, "entry_points", lambda: _EPs())
    provider_catalog._provider_plugins.cache_clear()
    try:
        plain = '{"verdict":"PASS","findings":[]}'
        assert extract_verified_effective_model(plain, "", provider="acme_ok") == "plugin-model-1"
        assert extract_verified_effective_model(plain, "", provider="someone_else") is None
        # Unattributed output never consults an installed plugin (supply or veto).
        assert extract_verified_effective_model(plain, "") is None
        telemetry = '{"type":"result","usage":{"model":"real-model"},"provenance":"provider"}'
        assert extract_verified_effective_model(telemetry, "") == "real-model"
        # Hook faults and malformed returns fail closed.
        assert extract_verified_effective_model(plain, "", provider="acme_raise") is None
        assert extract_verified_effective_model(plain, "", provider="acme_int") is None
        # Bundled Codex denial markers still veto valid stdout telemetry.
        for marker in ("model_not_found", "model_not_in_accessible_catalog", "defaulting to fallback model"):
            assert extract_verified_effective_model(telemetry, marker, provider="codex") is None
        assert "parser" not in inspect.signature(extract_verified_effective_model).parameters

        # Unregistered differently-cased configured provider must never inherit a registered plugin's hook.
        assert extract_verified_effective_model(plain, "", provider="Acme_Ok") is None
        assert provider_catalog.catalog_definition("Acme_Ok", exact=True) is None

        # Case-distinct registrations never select each other's hooks; ambiguous folded names resolve to nothing.
        entries["Acme_Case"] = {"name": "Acme_Case", "executable": "a1", "command": "a1 run", "parse_effective_model": plugin_parse}
        entries["acme_case"] = {"name": "acme_case", "executable": "a2", "command": "a2 run", "parse_effective_model": raising_parse}
        provider_catalog._provider_plugins.cache_clear()
        assert provider_catalog.catalog_definition("Acme_Case").parse_effective_model is plugin_parse
        assert provider_catalog.catalog_definition("acme_case").parse_effective_model is raising_parse
        assert provider_catalog.catalog_definition("ACME_CASE") is None
    finally:
        provider_catalog._provider_plugins.cache_clear()


def test_composed_governed_lifecycle_end_to_end_with_controls(tmp_path: Path) -> None:
    """Single coherent composed lifecycle pass exercising:
    1) cross-provider-first routing -> provider-wide outage -> same-provider distinct-model fallback,
    2) model-only outage routing to another authorized model vs provider-wide outage blocking all models,
    3) fresh plan -> independent challenge -> exact approval -> implementation -> rebase ->
       subsequent remediation -> restart -> approval/integration gate verification
       (with non-independent review & stale baseline negative controls).
    """
    from dataclasses import replace as dc_replace
    from stagemesh.domain import ExecutionKind
    from stagemesh.provider_acceptance import LIVE_PROVIDER_ACCEPTANCE_EVENT, run_live_provider_smoke
    from stagemesh.provider_operations import (
        OperationInputs,
        OperationRefusal,
        _current_delivery_inputs,
        finish_attempt,
        reserve_attempt,
    )
    from stagemesh.review_identity import command_snapshot
    from stagemesh.spec_planning import (
        APPROVAL_BINDING_STALE,
        APPROVAL_ROLE_CONFLICT,
        BOUNDARY_INTEGRATION,
        ApprovalAuthority,
        check_accountable_approval,
        freeze_planning_challenge,
        freeze_planning_spec,
        planning_artifact_paths,
        planning_challenge_path,
        record_planning_approval,
    )

    log_file = tmp_path / "calls.jsonl"
    alpha_stub = _make_dual_role_stub(tmp_path, "alpha", log_file)
    beta_stub = _make_dual_role_stub(tmp_path, "beta", log_file)
    authority = ApprovalAuthority("human:founder", "github:founder")
    cfg_data = {
        "governance_profile": "governed-sdd",
        "github": {"owner": "acme", "repo": "demo"},
        "authorization": {"unattended_providers": ["alpha", "beta"]},
        "planning_gate": {
            "require_approved_spec": True,
            "require_plan_challenge": True,
            "planner_provider": "alpha",
            "challenger_provider": "beta",
            "approval_authority": {
                "version": 1,
                "authority_id": authority.authority_id,
                "approver_id": authority.approver_id,
            },
        },
        "providers": {
            "alpha": {
                "command": _cmd(alpha_stub),
                "capabilities": ["IMPLEMENT", "REVIEW"],
                "models": ["model-a", "model-b", "model-c"],
                "role_models": {"IMPLEMENT": ["model-a"], "REVIEW": ["model-a", "model-b", "model-c"]},
            },
            "beta": {
                "command": _cmd(beta_stub),
                "capabilities": ["IMPLEMENT", "REVIEW"],
                "models": ["beta-1"],
                "role_models": {"IMPLEMENT": ["beta-1"], "REVIEW": ["beta-1"]},
            },
        },
        "routing": {
            "allow_same_provider_model_independence": True,
            "pools": {"IMPLEMENT": ["alpha", "beta"], "REVIEW": ["beta", "alpha"]},
        },
    }
    project, store, baseline = _init_repo(tmp_path, cfg_data)
    cfg = load_config(project, detect_remote=False)
    adapters = adapters_from_config(cfg, unattended=True)
    pool = ProviderPool(
        adapters,
        configured_stage_pools(cfg, adapters),
        project=project,
        require_independent=True,
        log=ProviderLog(echo=False),
        allow_same_provider_model_independence=True,
    )

    def _git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(project), *args], text=True).strip()

    task_id = "composed-1"
    with closing(store):
        for adapter in adapters:
            smoke = run_live_provider_smoke(adapter, timeout_seconds=30.0)
            assert smoke.status == "PASS", (adapter.name, smoke)
            store.add_audit_event(LIVE_PROVIDER_ACCEPTANCE_EVENT, smoke.to_payload())
        contract_hash, _ = _create_task(store, project, task_id, baseline)
        bound = store.task_contract(task_id)
        assert bound is not None

        # 1. Plan -> challenge -> exact accountable approval -> implement cand1 (alpha/model-a) -> rebase -> remediate -> review
        spec = {
            "behavior": ["Update app.py"],
            "affected_paths": ["app.py"],
            "acceptance_checks": ["pytest -q"],
            "contract_hash": contract_hash,
            "baseline_sha": baseline,
        }
        spec_path, _ = planning_artifact_paths(project, task_id)
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
        spec_hash = freeze_planning_spec(spec).digest
        challenge = {
            "version": 1,
            "planning_spec_hash": spec_hash,
            "planner_provider": "alpha",
            "challenger_provider": "beta",
            "verdict": "accept",
            "findings": [],
            "required_decisions": [],
        }
        chal_path = planning_challenge_path(project, task_id)
        chal_path.write_text(json.dumps(challenge, indent=2), encoding="utf-8")
        chal_hash = freeze_planning_challenge(challenge).digest

        for ev, prov, dig in (
            ("planning.spec_produced", "alpha", spec_hash),
            ("planning.challenge_produced", "beta", chal_hash),
        ):
            ex_id = store.start_execution(task_id=task_id, claim_id=None, kind=ExecutionKind.REVIEW, actor=prov)
            store.finish_execution(ex_id, ExecutionStatus.SUCCEEDED)
            store.add_audit_event(
                ev,
                {
                    "task_id": task_id,
                    "artifact_digest": dig,
                    "provider_invoked": True,
                    "execution_id": ex_id,
                    "provider": prov,
                },
            )

        alpha_adapter = next(a for a in adapters if a.name == "alpha")
        impl_cmd = command_snapshot("alpha", alpha_adapter.with_model("model-a", "IMPLEMENT").command_for("code"))
        claim1 = store.acquire_claim(task_id, "w1", 60.0)
        assert claim1 is not None
        # Negative control: unapproved implementation attempt must be refused
        with pytest.raises(OperationRefusal, match="operation_approval_not_current"):
            reserve_attempt(
                store,
                OperationInputs(task_id, "acme/demo", baseline, contract_hash, None, "IMPLEMENT", None, None, None, None),
                claim_id=claim1, command=impl_cmd,
            )
        store.release_claim(claim1)

        record_planning_approval(store, project, task_id, authority=authority, require_challenge=True)
        approved_impl_inputs = _current_delivery_inputs(store, project, task_id, "IMPLEMENT")
        assert approved_impl_inputs is not None
        impl_res = PooledExecutor(pool).run(store, task_id, None, project)
        assert impl_res.status is ExecutionStatus.SUCCEEDED and impl_res.candidate_sha is not None, impl_res
        cand1 = impl_res.candidate_sha
        store.bind_contract(task_id, cand1, baseline, int(bound["version"]), contract_hash, str(bound["canonical_json"]))

        # 2. Cross-provider-first -> provider-wide outage -> same-provider distinct-model -> model-only outage -> full outage
        cross = pool.evaluate(store, REVIEW, task_id=task_id, implementer="alpha", candidate_sha=cand1)
        cross_ok = [v.provider for v in cross if v.eligible]
        assert cross_ok and cross_ok[0] == "beta", [(v.provider, v.eligible, v.reason) for v in cross]

        pool.record_failure(store, REVIEW, task_id, "beta", "quota_exceeded")
        same_prov = pool.evaluate(store, REVIEW, task_id=task_id, implementer="alpha", candidate_sha=cand1)
        same_ok = [v.provider for v in same_prov if v.eligible]
        assert same_ok and same_ok[0] == "alpha", [(v.provider, v.eligible, v.reason) for v in same_prov]
        variants = pool.eligible_model_adapters(store, REVIEW, alpha_adapter, exclude_models=("model-a",))
        assert [v.requested_model_for("review") for v in variants] == ["model-b", "model-c"]

        pool.record_failure(store, REVIEW, task_id, "alpha", MODEL_UNAVAILABLE, model="model-b")
        variants_after_model = pool.eligible_model_adapters(store, REVIEW, alpha_adapter, exclude_models=("model-a",))
        assert [v.requested_model_for("review") for v in variants_after_model] == ["model-c"]

        pool.record_failure(store, REVIEW, task_id, "alpha", "quota_exceeded")
        exhausted = pool.evaluate(store, REVIEW, task_id=task_id, implementer="alpha", candidate_sha=cand1)
        assert [v.provider for v in exhausted if v.eligible] == []

        # 3. Audited rebase cand1 -> rebased_cand onto new_main, followed by audited remediation -> fixed_cand
        _git("checkout", baseline)
        (project / "other.py").write_text("y = 1\n", encoding="utf-8")
        _git("add", "other.py")
        _git("commit", "-m", "advance main")
        new_main = _git("rev-parse", "HEAD")

        (project / "app.py").write_text("x = 2\n", encoding="utf-8")
        _git("add", "app.py")
        _git("commit", "-m", "rebased")
        rebased_cand = _git("rev-parse", "HEAD")

        (project / "app.py").write_text("x = 3\n", encoding="utf-8")
        _git("add", "app.py")
        _git("commit", "-m", "remediated")
        fixed_cand = _git("rev-parse", "HEAD")
        store.add_candidate(task_id, rebased_cand, "alpha", durable_handoff=True)
        store.bind_contract(task_id, rebased_cand, new_main, int(bound["version"]), contract_hash, str(bound["canonical_json"]))
        store.add_audit_event(
            "candidate.implementation_identity_derived",
            {"task_id": task_id, "kind": "rebase", "candidate_sha": rebased_cand, "from_candidate": cand1},
        )
        store.add_audit_event(
            "integration.rebased",
            {"task_id": task_id, "from_candidate": cand1, "candidate_sha": rebased_cand, "onto": new_main, "ref": "refs/heads/main"},
        )

        # Audited remediation on rebased_cand -> fixed_cand
        rem_id = store.add_task_remediation(task_id, "REVIEW", rebased_cand)
        retry_id = store.add_audit_event(
            "task.remediation_queued",
            {"task_id": task_id, "candidate_sha": rebased_cand, "stage": "REVIEW", "budget_epoch": 0, "remediation_id": rem_id, "finding_count": 1},
        )
        store.conn.execute("UPDATE task_remediations SET retry_event_id=? WHERE id=?", (retry_id, rem_id))
        claim2 = store.acquire_claim(task_id, "w2", 60.0)
        assert claim2 is not None
        store.conn.execute("UPDATE retry_attempts SET state='CLAIMED', claim_id=? WHERE retry_event_id=?", (claim2, retry_id))
        store.conn.commit()
        r2 = reserve_attempt(
            store,
            dc_replace(approved_impl_inputs, candidate_sha=rebased_cand),
            claim_id=claim2, command=impl_cmd,
        )
        finish_attempt(store, r2, ExecutionStatus.SUCCEEDED, candidate_sha=fixed_cand)
        store.add_candidate(task_id, fixed_cand, "alpha", durable_handoff=True)
        store.bind_contract(task_id, fixed_cand, new_main, int(bound["version"]), contract_hash, str(bound["canonical_json"]))
        store.release_claim(claim2)

        rev_exec = store.start_execution(task_id=task_id, claim_id=None, kind=ExecutionKind.REVIEW, actor="beta")
        store.finish_execution(rev_exec, ExecutionStatus.SUCCEEDED, candidate_sha=fixed_cand)

    # 3. Simulate process restart with a fresh Store handle and verify gates + negative controls
    restarted = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    with closing(restarted):
        gate_ok = check_accountable_approval(
            restarted,
            project,
            task_id,
            BOUNDARY_INTEGRATION,
            candidate_sha=fixed_cand,
            reviewers=("beta",),
        )
        assert gate_ok is not None and gate_ok.allowed is True, gate_ok

        # Negative control: non-independent reviewer (same as approver) must be denied
        gate_conflict = check_accountable_approval(
            restarted,
            project,
            task_id,
            BOUNDARY_INTEGRATION,
            candidate_sha=fixed_cand,
            reviewers=(authority.approver_id,),
        )
        assert gate_conflict is not None and gate_conflict.allowed is False
        assert gate_conflict.reason == APPROVAL_ROLE_CONFLICT

        # Negative control: unlinked candidate on a different baseline must be denied as stale
        unlinked = "f" * 40
        restarted.add_candidate(task_id, unlinked, "alpha", durable_handoff=True)
        restarted.bind_contract(task_id, unlinked, new_main, int(bound["version"]), contract_hash, str(bound["canonical_json"]))
        gate_stale = check_accountable_approval(
            restarted,
            project,
            task_id,
            BOUNDARY_INTEGRATION,
            candidate_sha=unlinked,
            reviewers=("beta",),
        )
        assert gate_stale is not None and gate_stale.allowed is False
        assert gate_stale.reason == APPROVAL_BINDING_STALE

        # Negative control: an audited rebase whose source has no proven binding must be denied as stale.
        ghost_source = "9" * 40
        ghost_child = "8" * 40
        restarted.add_candidate(task_id, ghost_child, "alpha", durable_handoff=True)
        restarted.bind_contract(task_id, ghost_child, new_main, int(bound["version"]), contract_hash, str(bound["canonical_json"]))
        restarted.add_audit_event(
            "candidate.implementation_identity_derived",
            {"task_id": task_id, "kind": "rebase", "candidate_sha": ghost_child, "from_candidate": ghost_source},
        )
        restarted.add_audit_event(
            "integration.rebased",
            {"task_id": task_id, "from_candidate": ghost_source, "candidate_sha": ghost_child, "onto": new_main, "ref": "refs/heads/main"},
        )
        gate_ghost = check_accountable_approval(
            restarted, project, task_id, BOUNDARY_INTEGRATION, candidate_sha=ghost_child, reviewers=("beta",),
        )
        assert gate_ghost is not None and gate_ghost.allowed is False
        assert gate_ghost.reason == APPROVAL_BINDING_STALE

        # Negative control on the exact-approved-baseline path: a derived rebase whose source has no binding.
        ghost_same_child = "7" * 40
        restarted.add_candidate(task_id, ghost_same_child, "alpha", durable_handoff=True)
        restarted.bind_contract(task_id, ghost_same_child, baseline, int(bound["version"]), contract_hash, str(bound["canonical_json"]))
        restarted.add_audit_event(
            "candidate.implementation_identity_derived",
            {"task_id": task_id, "kind": "rebase", "candidate_sha": ghost_same_child, "from_candidate": "6" * 40},
        )
        gate_same = check_accountable_approval(
            restarted, project, task_id, BOUNDARY_INTEGRATION, candidate_sha=ghost_same_child, reviewers=("beta",),
        )
        assert gate_same is not None and gate_same.allowed is False
        assert gate_same.reason == APPROVAL_BINDING_STALE

        # Negative control: incomplete rebase (derived kind="rebase" from proven same-baseline cand1,
        # without matching integration.rebased receipt) must fail closed as stale.
        incomplete_rebase_child = "5" * 40
        restarted.add_candidate(task_id, incomplete_rebase_child, "alpha", durable_handoff=True)
        restarted.bind_contract(task_id, incomplete_rebase_child, baseline, int(bound["version"]), contract_hash, str(bound["canonical_json"]))
        restarted.add_audit_event(
            "candidate.implementation_identity_derived",
            {"task_id": task_id, "kind": "rebase", "candidate_sha": incomplete_rebase_child, "from_candidate": cand1},
        )
        gate_incomplete = check_accountable_approval(
            restarted, project, task_id, BOUNDARY_INTEGRATION, candidate_sha=incomplete_rebase_child, reviewers=("beta",),
        )
        assert gate_incomplete is not None and gate_incomplete.allowed is False
        assert gate_incomplete.reason == APPROVAL_BINDING_STALE
