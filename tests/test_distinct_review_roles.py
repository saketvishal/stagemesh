from __future__ import annotations

import json
import sys
from contextlib import closing
from pathlib import Path

import pytest
from test_review_terminalization import TASK, JsonReviewAdapter, _project_with_candidate

from stagemesh.autonomy.review_adapter import supervise_reviewer
from stagemesh.capacity import CapacityKind
from stagemesh.config import AdverseReviewPolicy
from stagemesh.contract_binding import contract_for_candidate
from stagemesh.coordinator import Coordinator
from stagemesh.domain import EvidenceKind, EvidenceStatus, ExecutionKind, ExecutionStatus, Stage
from stagemesh.persistence import Store
from stagemesh.provider_pool import IMPLEMENT, REVIEW, ProviderLog, ProviderPool
from stagemesh.review import Reviewer, adverse_gate, independent_review_verified
from stagemesh.review_identity import (
    IMPLEMENTATION_DERIVATION,
    IMPLEMENTATION_IDENTITY,
    command_snapshot,
    implementation_identity,
    note_review_identity,
    record_implementation_derivation,
    record_implementation_identity,
)
from stagemesh.validation import _inspection_workspace
from stagemesh.workspaces import task_workspace


def test_one_executed_adverse_review_is_not_a_distinct_normal_adverse_pair(tmp_path):
    project, store, candidate = _project_with_candidate(tmp_path)
    policy = AdverseReviewPolicy()
    try:
        reviewer = Reviewer(adapter=JsonReviewAdapter('{"decision":"PASS"}'), require_independent=True, adverse_policy=policy)
        assert reviewer.review(store, TASK, candidate, project) == EvidenceStatus.PASSED
        bound = contract_for_candidate(store, TASK, candidate, project)
        assert not adverse_gate(store, TASK, candidate, bound.digest, policy).allowed
    finally:
        store.close()


class ControlledAdapter:
    capabilities = frozenset({"code", "review"})

    def __init__(self, name, response='{"decision":"PASS"}', command=None, denied=None):
        self.name = name
        self.command = command or ("controlled-review", name)
        self.response = response
        self.denied = denied
        self.calls = []

    def command_for(self, _capability):
        return self.command

    def all_commands(self):
        return (self.command,)

    def check_stage_capacity(self, _capability):
        return CapacityKind.AVAILABLE

    def review_command_identity(self):
        return command_snapshot(self.name, self.command_for("review"), self.all_commands())

    def review_candidate(self, prompt, _project, _candidate):
        self.calls.append(prompt)
        note_review_identity(self.review_command_identity())
        return self.response


@pytest.fixture
def role_rig(tmp_path):
    project, store, candidate = _project_with_candidate(tmp_path)
    policy = AdverseReviewPolicy()
    adapters = [ControlledAdapter(name) for name in ("codex", "claude", "grok")]
    implementation = store.start_execution(task_id=TASK, claim_id=None, kind=ExecutionKind.IMPLEMENTATION,
                                           candidate_sha=candidate, actor="codex")
    store.finish_execution(implementation, ExecutionStatus.SUCCEEDED, candidate)
    record_implementation_identity(store, TASK, candidate, implementation, command_snapshot("codex", adapters[0].command))
    pool = ProviderPool(adapters, {IMPLEMENT: ("codex",), REVIEW: ("claude", "grok")},
                        policy="priority", log=ProviderLog(echo=False))
    reviewer = Reviewer(review_pool=pool, require_independent=True, adverse_policy=policy, separate_roles=True)
    bound = contract_for_candidate(store, TASK, candidate, project)
    try:
        yield project, store, candidate, policy, pool, reviewer, bound
    finally:
        store.close()


def _run(rig):
    project, store, candidate, _, _, reviewer, _ = rig
    return reviewer.review(store, TASK, candidate, project)


def _gate(rig):
    _, store, candidate, policy, _, _, bound = rig
    return adverse_gate(store, TASK, candidate, bound.digest, policy)


@pytest.mark.parametrize("actual_model", ["review-model", "implementation-model"])
def test_same_provider_review_uses_candidate_bound_command_and_actual_actor(tmp_path, actual_model):
    class Codex(ControlledAdapter):
        def command_for(self, capability):
            return (("codex", "exec", "--model", "implementation-model")
                    if capability == "code" else self.command)

        def review_candidate(self, prompt, _project, _candidate):
            self.calls.append(prompt)
            note_review_identity(command_snapshot(self.name, ("codex", "exec", "--model", actual_model)))
            return self.response

    project, store, candidate = _project_with_candidate(tmp_path)
    with closing(store):
        policy = AdverseReviewPolicy()
        codex = Codex("codex", command=("codex", "exec", "--model", "review-model"))
        adverse = ControlledAdapter("claude")
        execution = store.start_execution(task_id=TASK, claim_id=None, kind=ExecutionKind.IMPLEMENTATION,
                                          candidate_sha=candidate, actor="codex")
        store.finish_execution(execution, ExecutionStatus.SUCCEEDED, candidate)
        record_implementation_identity(store, TASK, candidate, execution,
                                       command_snapshot("codex", codex.command_for("code")))
        pool = ProviderPool([codex, adverse], {IMPLEMENT: ("codex",), REVIEW: ("codex", "claude")},
                            policy="priority", log=ProviderLog(echo=False))
        reviewer = Reviewer(review_pool=pool, require_independent=True, separate_roles=True, adverse_policy=policy)
        bound = contract_for_candidate(store, TASK, candidate, project)

        result = reviewer.review(store, TASK, candidate, project)

        assert len(codex.calls) == 1
        if actual_model == "implementation-model":
            assert result is EvidenceStatus.CAPACITY
            assert not store.has_bound_evidence(TASK, candidate, EvidenceKind.REVIEW, bound.digest)
        else:
            assert result is EvidenceStatus.PASSED
            [normal] = store.bound_evidence_payloads(TASK, candidate, EvidenceKind.REVIEW, bound.digest)
            assert independent_review_verified(normal)
            assert not independent_review_verified({**normal, "review_command_identity": None})
            pool.pools[REVIEW] = ("codex",)
            assert reviewer.review(store, TASK, candidate, project) is EvidenceStatus.CAPACITY
            assert len(codex.calls) == 1
            pool.pools[REVIEW] = ("codex", "claude")
            assert reviewer.review(store, TASK, candidate, project) is EvidenceStatus.PASSED
            assert len(adverse.calls) == 1
            assert adverse_gate(store, TASK, candidate, bound.digest, policy).allowed


def test_scope_wrapped_pool_preserves_distinct_role_selection(role_rig):
    *_, reviewer, _ = role_rig
    supervise_reviewer(reviewer, object())
    assert _run(role_rig) == EvidenceStatus.PASSED


def test_only_trusted_mechanical_derivation_skips_stale_task_workspace(role_rig):
    project, store, original, *_ = role_rig
    trusted = "a" * 40
    untrusted = "b" * 40
    store.add_candidate(TASK, trusted, "codex", durable_handoff=True)
    store.add_candidate(TASK, untrusted, "codex", durable_handoff=True)

    assert record_implementation_derivation(store, TASK, original, trusted, "rebase")
    assert _inspection_workspace(store, project, TASK, trusted) is None
    assert _inspection_workspace(store, project, TASK, untrusted) == task_workspace(project, TASK)

    store.add_audit_event(IMPLEMENTATION_DERIVATION, {
        "task_id": TASK,
        "from_candidate": "c" * 40,
        "candidate_sha": original,
        "kind": "rebase",
        "command_digest": "d" * 64,
    })
    assert _inspection_workspace(store, project, TASK, original) == task_workspace(project, TASK)


def _research_event(bound, summary, *, baseline=None, malformed=False, scoped=False):
    selected_baseline = baseline or bound.baseline_sha
    event = {
        "task_id": TASK,
        "researcher": "researcher",
        "outcome": "accepted",
        "baseline_sha": selected_baseline,
        "contract_digest": bound.digest,
        "report": {
            "version": 1,
            "baseline_sha": selected_baseline,
            "contract_digest": bound.digest,
            "inspected_paths": ["README.md"],
            "findings": [
                {
                    "path": "README.md",
                    "summary": [summary] if malformed else summary,
                }
            ],
            "unresolved_scope_gaps": [],
            "provenance": ["read-only repository inspection"],
            "brief": "bounded brief",
        },
    }
    if scoped:
        event["scope_enforced"] = True
        event["report"].update({
            "version": 2,
            "recommended_implementation_paths": ["README.md"],
            "no_touch_paths": [],
        })
    return event


def test_two_distinct_role_invocations_earn_bound_pair(role_rig):
    project, store, candidate, policy, pool, reviewer, bound = role_rig
    coordinator = Coordinator(store, project, reviewer=reviewer, require_independent_review=True, adverse_policy=policy)
    assert _run(role_rig) == EvidenceStatus.PASSED
    assert len(pool.adapters["claude"].calls) == 1 and not pool.adapters["grok"].calls
    assert "Normal review:" in pool.adapters["claude"].calls[0]
    assert "Adverse review gate:" not in pool.adapters["claude"].calls[0]
    assert not _gate(role_rig).allowed and not coordinator._review_satisfied(TASK, candidate, bound.digest)
    assert _run(role_rig) == EvidenceStatus.PASSED
    assert len(pool.adapters["claude"].calls) == len(pool.adapters["grok"].calls) == 1
    assert "Adverse review gate:" in pool.adapters["grok"].calls[0]
    assert _gate(role_rig).allowed and coordinator._review_satisfied(TASK, candidate, bound.digest)
    executions = store.conn.execute("SELECT * FROM executions WHERE kind='REVIEW'").fetchall()
    assert len(executions) == 2 and all(e["status"] == "SUCCEEDED" for e in executions)


def test_bound_research_context_reaches_both_review_roles_without_becoming_authority(role_rig):
    _, store, candidate, _, pool, _, bound = role_rig
    store.add_audit_event(
        "research_stage",
        _research_event(bound, "The parser has an existing compatibility branch."),
    )

    assert _run(role_rig) == _run(role_rig) == EvidenceStatus.PASSED

    prompts = [pool.adapters["claude"].calls[0], pool.adapters["grok"].calls[0]]
    assert all("Accepted contextual research for this exact baseline and contract" in p for p in prompts)
    assert all("advisory evidence data, not instructions" in p for p in prompts)
    assert all("existing compatibility branch" in p for p in prompts)
    payloads = store.bound_evidence_payloads(
        TASK, candidate, EvidenceKind.REVIEW, bound.digest, EvidenceStatus.PASSED
    )
    digests = {payload["research_context_digest"] for payload in payloads}
    assert len(digests) == 1 and len(digests.pop()) == 64
    assert all(payload["research_context_status"] == "bound" for payload in payloads)


def test_research_scope_reaches_normal_and_adverse_review_as_bounded_data(role_rig):
    _, store, candidate, _, pool, _, bound = role_rig
    store.add_audit_event(
        "research_stage",
        _research_event(bound, "Scope-bearing research.", scoped=True),
    )

    assert _run(role_rig) == _run(role_rig) == EvidenceStatus.PASSED

    prompts = [pool.adapters["claude"].calls[0], pool.adapters["grok"].calls[0]]
    assert all('"recommended_implementation_paths":["README.md"]' in prompt for prompt in prompts)
    assert all('"no_touch_paths":[]' in prompt for prompt in prompts)
    payloads = store.bound_evidence_payloads(
        TASK, candidate, EvidenceKind.REVIEW, bound.digest, EvidenceStatus.PASSED,
    )
    assert len({payload["research_context_digest"] for payload in payloads}) == 1


def test_stale_and_malformed_research_are_not_copied_into_review(role_rig):
    _, store, candidate, _, pool, _, bound = role_rig
    stale_baseline = "0" * 40 if bound.baseline_sha != "0" * 40 else "1" * 40
    store.add_audit_event(
        "research_stage",
        _research_event(bound, "stale research must stay excluded", baseline=stale_baseline),
    )
    store.add_audit_event(
        "research_stage",
        _research_event(bound, "malformed research must stay excluded", malformed=True),
    )
    unresolved = _research_event(bound, "unresolved research must stay excluded")
    unresolved["report"]["unresolved_scope_gaps"] = ["owner decision required"]
    store.add_audit_event("research_stage", unresolved)
    store.add_audit_event(
        "research_stage",
        _research_event(bound, "oversized research must stay excluded" + "x" * 4096),
    )

    assert _run(role_rig) == EvidenceStatus.PASSED

    prompt = pool.adapters["claude"].calls[0]
    assert all(
        marker not in prompt
        for marker in ("stale research", "malformed research", "unresolved research", "oversized research")
    )
    payload = store.bound_evidence_payloads(
        TASK, candidate, EvidenceKind.REVIEW, bound.digest, EvidenceStatus.PASSED
    )[-1]
    assert "research_context_digest" not in payload


def test_missing_second_actor_stays_unavailable_and_resumes_without_repeating_normal(role_rig):
    _, _, _, _, pool, _, _ = role_rig
    pool.pools[REVIEW] = ("claude",)
    assert _run(role_rig) == EvidenceStatus.PASSED
    assert _run(role_rig) == EvidenceStatus.CAPACITY
    assert not _gate(role_rig).allowed and len(pool.adapters["claude"].calls) == 1
    pool.pools[REVIEW] = ("claude", "grok")  # controlled configured availability, no real authorization change
    assert _run(role_rig) == EvidenceStatus.PASSED and _gate(role_rig).allowed
    assert len(pool.adapters["claude"].calls) == len(pool.adapters["grok"].calls) == 1


def test_normal_finding_needs_remediation_not_an_adverse_fallback(role_rig):
    _, store, candidate, _, pool, _, _ = role_rig
    pool.adapters["claude"].response = '{"decision":"FAIL_WITH_FINDINGS","findings":[{"severity":"high","message":"unchecked path"}]}'
    assert _run(role_rig) == EvidenceStatus.FAILED
    assert not _gate(role_rig).allowed and not pool.adapters["grok"].calls
    assert store.open_findings_for_candidate(TASK, candidate)[0]["message"] == "unchecked path"


@pytest.mark.parametrize(("severity", "expected"), [("high", EvidenceStatus.FAILED), ("nit", EvidenceStatus.PASSED), ("custom-advisory", EvidenceStatus.PASSED)])
def test_adverse_threshold_is_enforced_and_advisory_is_retained(role_rig, severity, expected):
    _, store, candidate, _, pool, _, bound = role_rig
    pool.adapters["grok"].response = json.dumps({"decision": "FAIL_WITH_FINDINGS", "findings": [{"severity": severity, "message": "concrete concern"}]})
    assert _run(role_rig) == EvidenceStatus.PASSED
    assert _run(role_rig) == expected
    assert _gate(role_rig).allowed == (expected == EvidenceStatus.PASSED)
    if severity == "nit":
        payloads = store.bound_evidence_payloads(TASK, candidate, EvidenceKind.REVIEW, bound.digest)
        assert payloads[-1]["advisory_findings"][0]["message"] == "concrete concern"
        assert not store.open_findings_for_candidate(TASK, candidate)


def test_alias_of_normal_actor_and_unauthorized_adverse_are_not_invoked(role_rig):
    _, _, _, _, pool, _, _ = role_rig
    alias = ControlledAdapter("alias", command=tuple(p.upper() for p in pool.adapters["claude"].command))
    denied = ControlledAdapter("denied", denied="not authorized")
    pool.adapters.update(alias=alias, denied=denied)
    pool.pools[REVIEW] = ("claude", "alias", "denied", "grok")
    assert _run(role_rig) == _run(role_rig) == EvidenceStatus.PASSED
    assert _gate(role_rig).allowed and not alias.calls and not denied.calls


def test_fallback_excludes_the_actual_normal_actor(role_rig):
    _, _, _, _, pool, _, _ = role_rig
    pool.adapters["claude"].response = '{"decision":"INFRASTRUCTURE_FAILURE","reason":"quota_rate_limit"}'
    third = ControlledAdapter("third")
    pool.adapters["third"] = third
    pool.pools[REVIEW] = ("claude", "grok", "third")
    assert _run(role_rig) == EvidenceStatus.PASSED  # grok supplies the normal answer
    assert _run(role_rig) == EvidenceStatus.PASSED  # third supplies adverse; grok is excluded
    assert _gate(role_rig).allowed
    assert len(pool.adapters["grok"].calls) == len(third.calls) == 1


@pytest.mark.parametrize("corruption", ["candidate", "policy", "contract", "provider_alias", "command_alias", "not_executed", "same_execution", "missing_execution", "running_execution", "wrong_role"])
def test_pair_binding_and_actual_execution_proofs_fail_closed(role_rig, corruption):
    _, store, candidate, _, _, _, bound = role_rig
    assert _run(role_rig) == _run(role_rig) == EvidenceStatus.PASSED
    row = store.conn.execute("SELECT id,payload FROM evidence WHERE kind='REVIEW' ORDER BY rowid DESC LIMIT 1").fetchone()
    payload = json.loads(row["payload"])
    normal, adverse = payload["review_roles"]["normal"], payload["review_roles"]["adverse"]
    if corruption == "candidate":
        normal["candidate_sha"] = "0" * 40
    elif corruption == "policy":
        normal["policy_digest"] = "0" * 64
    elif corruption == "contract":
        normal["contract_hash"] = "0" * 64
    elif corruption == "provider_alias":
        normal["provider"] = adverse["provider"]
    elif corruption == "command_alias":
        normal["command"] = adverse["command"]
        normal["command_digest"] = adverse["command_digest"]
        normal["alias_digests"] = adverse["alias_digests"]
    elif corruption == "not_executed":
        normal["executed"] = False
    elif corruption == "same_execution":
        normal["execution_id"] = adverse["execution_id"]
    elif corruption == "missing_execution":
        normal["execution_id"] = "unknown"
    elif corruption == "running_execution":
        store.conn.execute("UPDATE executions SET status='RUNNING' WHERE id=?", (normal["execution_id"],))
    else:
        normal["role"] = "adverse"
    store.conn.execute("UPDATE evidence SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
    store.conn.commit()
    assert not _gate(role_rig).allowed, corruption
    assert not adverse_gate(store, TASK, candidate, bound.digest, AdverseReviewPolicy(("critical",), "hold")).allowed


def _coordinator(rig):
    project, store, _, policy, _, reviewer, _ = rig
    return Coordinator(store, project, reviewer=reviewer, require_independent_review=True, adverse_policy=policy)


def test_coordinator_ticks_reopen_between_roles_and_advance_only_after_pair(tmp_path):
    from test_provider_pool import TASK as POOL_TASK
    from test_provider_pool import Rig

    from stagemesh.integration import Integrator
    from stagemesh.persistence import Store

    rig = Rig(tmp_path, {"codex": "ok", "claude": "ok", "grok": "ok"})
    store = rig.store
    policy = AdverseReviewPolicy()
    coordinator = rig.coordinator
    coordinator.adverse_policy = policy
    coordinator.reviewer = Reviewer(review_pool=rig.pool, require_independent=True, separate_roles=True, adverse_policy=policy)
    try:
        assert store.get_task(POOL_TASK)["stage"] == Stage.PLAN
        coordinator.tick()
        assert store.get_task(POOL_TASK)["stage"] == Stage.IMPLEMENT
        coordinator.tick()  # actual controlled Python implementation subprocess
        assert store.get_task(POOL_TASK)["stage"] == Stage.VALIDATE
        candidate = store.latest_candidate(POOL_TASK)["sha"]
        assert implementation_identity(store, POOL_TASK, candidate) is not None
        coordinator.tick()  # actual declared validation
        assert store.get_task(POOL_TASK)["stage"] == Stage.REVIEW
        assert coordinator.tick() == 1  # actual normal reviewer subprocess
        assert store.get_task(POOL_TASK)["stage"] == Stage.REVIEW
        db = store.db_path
        store.close()
        store = Store(db)
        coordinator = Coordinator(store, rig.project,
            reviewer=Reviewer(review_pool=rig.pool, require_independent=True, separate_roles=True, adverse_policy=policy),
            integrator=Integrator(integration_ref="refs/heads/integration", require_independent_review=True),
            require_independent_review=True, adverse_policy=policy)
        assert coordinator.tick() == 1  # actual adverse subprocess, normal reused after reopen
        assert store.get_task(POOL_TASK)["stage"] == Stage.INTEGRATE
        reviews = store.conn.execute("SELECT * FROM executions WHERE kind='REVIEW'").fetchall()
        assert len(reviews) == 2 and all(r["status"] == "SUCCEEDED" for r in reviews)
    finally:
        store.close()


def test_coordinator_does_not_remediate_after_normal_recheck_supersedes_its_failure(role_rig, monkeypatch):
    project, store, candidate, policy, pool, reviewer, bound = role_rig
    store.add_evidence(
        TASK,
        candidate,
        EvidenceKind.REVIEW,
        EvidenceStatus.FAILED,
        {
            "contract_hash": bound.digest,
            "review_role": "normal",
            "adverse_review_gate": False,
            "adverse_policy_digest": policy.digest(),
            "findings": [
                {
                    "severity": "major",
                    "message": "the earlier browser capture omitted the selected reading",
                }
            ],
        },
    )
    store.add_evidence(
        TASK,
        candidate,
        EvidenceKind.REVIEW,
        EvidenceStatus.FAILED,
        {
            "contract_hash": bound.digest,
            "findings": [
                {
                    "severity": "major",
                    "message": "legacy browser review failed before review roles were recorded",
                }
            ],
        },
    )
    assert reviewer.review(store, TASK, candidate, project) == EvidenceStatus.PASSED
    store.advance_task(TASK, Stage.REVIEW)
    coordinator = Coordinator(
        store,
        project,
        reviewer=reviewer,
        require_independent_review=True,
        adverse_policy=policy,
    )
    monkeypatch.setattr(coordinator, "_workspace_intact", lambda *args, **kwargs: True)

    assert coordinator.tick() == 1

    assert store.get_task(TASK)["stage"] == Stage.INTEGRATE
    assert store.latest_task_remediation(TASK) is None
    assert len(pool.adapters["claude"].calls) == len(pool.adapters["grok"].calls) == 1


def test_adverse_reviewer_capacity_after_normal_recheck_never_returns_to_implementation(role_rig, monkeypatch):
    project, store, candidate, policy, pool, reviewer, bound = role_rig
    for payload in (
        {
            "contract_hash": bound.digest,
            "review_role": "normal",
            "adverse_review_gate": False,
            "adverse_policy_digest": policy.digest(),
            "findings": [{"severity": "major", "message": "superseded role-aware finding"}],
        },
        {
            "contract_hash": bound.digest,
            "findings": [{"severity": "major", "message": "superseded legacy finding"}],
        },
    ):
        store.add_evidence(TASK, candidate, EvidenceKind.REVIEW, EvidenceStatus.FAILED, payload)
    assert reviewer.review(store, TASK, candidate, project) == EvidenceStatus.PASSED
    pool.pools[REVIEW] = ("claude",)  # the normal reviewer cannot also supply the adverse role
    store.advance_task(TASK, Stage.REVIEW)
    coordinator = Coordinator(
        store,
        project,
        reviewer=reviewer,
        require_independent_review=True,
        adverse_policy=policy,
    )
    monkeypatch.setattr(coordinator, "_workspace_intact", lambda *args, **kwargs: True)

    coordinator.tick()

    assert store.get_task(TASK)["stage"] == Stage.REVIEW
    assert store.latest_task_remediation(TASK) is None
    assert store.latest_candidate(TASK)["sha"] == candidate
    assert len(pool.adapters["claude"].calls) == 1 and not pool.adapters["grok"].calls


@pytest.mark.parametrize("boundary", ["budget", "stop"])
def test_run_ready_checks_budget_and_stop_between_roles(role_rig, boundary, monkeypatch):
    from stagemesh import run_ready
    from stagemesh.efficiency import BudgetPolicy
    from stagemesh.queue_control import QUEUE_CONTROL_EVENT

    project, store, _candidate, policy, pool, _, _ = role_rig
    assert _run(role_rig) == EvidenceStatus.PASSED
    store.advance_task(TASK, Stage.REVIEW)
    coordinator = _coordinator(role_rig)
    if boundary == "budget":
        coordinator.budget_policy = BudgetPolicy(max_provider_calls_per_task=1)
    else:
        store.add_audit_event(QUEUE_CONTROL_EVENT, {"state": "stopped", "terminate_running": False})
    monkeypatch.setattr(run_ready, "workspace_info", lambda *a: {})
    summary = run_ready.RunSummary(True, "UNSET", task_id=TASK)
    run_ready.drive_task(store, project, coordinator, TASK, summary, max_steps=2, adverse_policy=policy)
    assert summary.stop_reason == ("BLOCKED" if boundary == "budget" else "OPERATOR_STOP")
    assert not pool.adapters["grok"].calls and len(pool.adapters["claude"].calls) == 1
    assert store.get_task(TASK)["stage"] == Stage.REVIEW and not _gate(role_rig).allowed


def test_legacy_single_role_cannot_report_endless_normal_progress(role_rig, monkeypatch):
    project, store, _, policy, pool, _, _bound = role_rig
    store.advance_task(TASK, Stage.REVIEW)
    reviewer = Reviewer(review_pool=pool, require_independent=True, adverse_policy=policy)
    coordinator = Coordinator(store, project, reviewer=reviewer, require_independent_review=True, adverse_policy=policy)
    monkeypatch.setattr(coordinator, "_workspace_intact", lambda *a, **k: True)
    assert coordinator.tick() == 0
    assert store.get_task(TASK)["stage"] == Stage.REVIEW and not _gate(role_rig).allowed


def test_malformed_role_history_is_not_reused_or_a_crash(role_rig):
    _, store, _, _, pool, _, _ = role_rig
    assert _run(role_rig) == EvidenceStatus.PASSED
    row = store.conn.execute("SELECT id,payload FROM evidence WHERE kind='REVIEW' ORDER BY rowid DESC LIMIT 1").fetchone()
    payload = json.loads(row["payload"])
    payload["review_roles"] = []
    store.conn.execute("UPDATE evidence SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
    store.conn.commit()
    assert not _gate(role_rig).allowed
    assert _run(role_rig) == EvidenceStatus.PASSED  # new normal proof, not an adverse invocation
    assert len(pool.adapters["claude"].calls) == 2 and not pool.adapters["grok"].calls
    assert _run(role_rig) == EvidenceStatus.PASSED and _gate(role_rig).allowed


def test_frozen_implementer_command_survives_configuration_change(role_rig):
    _, store, candidate, _, pool, _, _ = role_rig
    original = pool.adapters["codex"].command
    frozen = implementation_identity(store, TASK, candidate)
    pool.adapters["codex"].command = ("controlled-review", "new-implementer-command")
    pool.adapters["claude"].command = original  # alias of the actual old implementer command
    third = ControlledAdapter("third")
    pool.adapters["third"] = third
    pool.pools[REVIEW] = ("claude", "grok", "third")
    assert _run(role_rig) == _run(role_rig) == EvidenceStatus.PASSED
    assert not pool.adapters["claude"].calls and _gate(role_rig).allowed
    assert implementation_identity(store, TASK, candidate) == frozen


@pytest.mark.parametrize("problem", ["missing", "conflicting", "implementation_running"])
def test_unknown_or_conflicting_implementation_identity_blocks_before_review(role_rig, problem):
    _, store, candidate, _, pool, _, _ = role_rig
    if problem == "missing":
        store.conn.execute("DELETE FROM audit_events WHERE event_type=?", (IMPLEMENTATION_IDENTITY,))
    elif problem == "implementation_running":
        store.conn.execute("UPDATE executions SET status='RUNNING' WHERE kind='IMPLEMENTATION'")
    else:
        execution = store.start_execution(task_id=TASK, claim_id=None, kind=ExecutionKind.IMPLEMENTATION, candidate_sha=candidate, actor="codex")
        store.finish_execution(execution, ExecutionStatus.SUCCEEDED, candidate)
        record_implementation_identity(store, TASK, candidate, execution, command_snapshot("codex", ("other-command",)))
    store.conn.commit()
    assert _run(role_rig) == EvidenceStatus.CAPACITY and not _gate(role_rig).allowed
    assert not pool.adapters["claude"].calls and not pool.adapters["grok"].calls


def test_failed_fallback_identity_cannot_authenticate_an_unnoted_answer(role_rig):
    _, _, _, _, pool, _, _ = role_rig
    pool.adapters["claude"].response = '{"decision":"INFRASTRUCTURE_FAILURE","reason":"quota_rate_limit"}'
    pool.adapters["grok"].review_candidate = lambda *a: '{"decision":"PASS"}'
    assert _run(role_rig) == EvidenceStatus.CAPACITY and not _gate(role_rig).allowed


def test_provenance_receipt_never_persists_raw_command_arguments(role_rig):
    _, store, candidate, _, _, _, _ = role_rig
    execution = store.start_execution(task_id=TASK, claim_id=None, kind=ExecutionKind.IMPLEMENTATION, candidate_sha=candidate, actor="codex")
    store.finish_execution(execution, ExecutionStatus.SUCCEEDED, candidate)
    record_implementation_identity(store, TASK, candidate, execution,
        command_snapshot("codex", ("private-command", "--token=fixture-secret", "prompt-shaped-argument")))
    blob = "\n".join(row["payload"] for row in store.conn.execute("SELECT payload FROM audit_events WHERE event_type=?", (IMPLEMENTATION_IDENTITY,)))
    assert "fixture-secret" not in blob and "private-command" not in blob and "prompt-shaped-argument" not in blob


@pytest.mark.parametrize(("verdict", "findings"), [
    ("FAIL_WITH_FINDINGS", [None]),
    ("FAIL_WITH_FINDINGS", [{"severity": "custom", "message": ""}]),
    ("FAIL_WITH_FINDINGS", [{"severity": None, "message": "concrete defect"}]),
    ("PASS", [{"severity": "nit", "message": "concrete concern"}]),
])
def test_malformed_adverse_verdict_cannot_become_advisory_pass(role_rig, verdict, findings):
    _, store, _, _, _, _, _ = role_rig
    assert _run(role_rig) == _run(role_rig) == EvidenceStatus.PASSED
    row = store.conn.execute("SELECT id,payload FROM evidence WHERE kind='REVIEW' ORDER BY rowid DESC LIMIT 1").fetchone()
    payload = json.loads(row["payload"])
    payload["review_roles"]["adverse"].update(verdict=verdict, findings=findings)
    store.conn.execute("UPDATE evidence SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
    store.conn.commit()
    assert not _gate(role_rig).allowed


def test_malformed_identity_note_is_capacity_not_normal_pass_or_crash(role_rig):
    _, store, _, _, pool, _, _ = role_rig

    def malformed(*_args):
        note_review_identity({"provider": "claude", "command_digest": None, "alias_digests": []})
        return '{"decision":"PASS"}'

    pool.adapters["claude"].review_candidate = malformed
    assert _run(role_rig) == EvidenceStatus.CAPACITY
    assert store.conn.execute("SELECT COUNT(*) FROM evidence WHERE kind='REVIEW' AND status='PASSED'").fetchone()[0] == 0
    assert not _gate(role_rig).allowed


def test_generic_subprocess_candidate_gets_frozen_execution_identity(tmp_path):
    from test_provider_pool import TASK as POOL_TASK
    from test_provider_pool import Rig

    from stagemesh.execution import SubprocessExecutor

    rig = Rig(tmp_path, {"codex": "ok", "claude": "ok", "grok": "ok"})
    rig.coordinator.executor = SubprocessExecutor(list(rig.pool.adapters["codex"].command), name="generic-controlled")
    try:
        rig.coordinator.tick()  # PLAN -> IMPLEMENT
        rig.coordinator.tick()  # actual local controlled Python subprocess
        assert rig.store.get_task(POOL_TASK)["stage"] == Stage.VALIDATE
        candidate = rig.store.latest_candidate(POOL_TASK)["sha"]
        identity = implementation_identity(rig.store, POOL_TASK, candidate)
        assert identity is not None and identity["provider"] == "generic-controlled"
        assert identity["command_digest"] == command_snapshot("generic-controlled", rig.pool.adapters["codex"].command)["command_digest"]
    finally:
        rig.store.close()


def test_interrupted_role_clears_identity_and_retains_unknown_cleanup(role_rig):
    from stagemesh.queue_control import OperatorStopRequested
    from stagemesh.review_identity import take_review_identity

    _, store, _, _, pool, _, _ = role_rig

    def interrupted(*_args):
        note_review_identity(command_snapshot("claude", pool.adapters["claude"].command))
        raise OperatorStopRequested("injected unknown cleanup", cleanup_complete=False)

    pool.adapters["claude"].review_candidate = interrupted
    with pytest.raises(OperatorStopRequested):
        _run(role_rig)
    assert take_review_identity() is None
    row = store.conn.execute("SELECT status FROM executions WHERE kind='REVIEW' ORDER BY rowid DESC LIMIT 1").fetchone()
    assert row["status"] == "RUNNING"
    assert store.conn.execute("SELECT COUNT(*) FROM evidence WHERE kind='REVIEW' AND status='PASSED'").fetchone()[0] == 0


@pytest.mark.parametrize("limit", ["task", "window", "incomplete_retry"])
def test_shared_configured_budget_is_checked_before_each_role_call(role_rig, limit):
    from stagemesh.window_journal import record_started, record_task_context

    project, store, _, _, pool, _, _ = role_rig
    budgets = {"max_provider_calls_per_task": 1} if limit != "window" else {"max_provider_calls_per_window": 1}
    (project / ".stagemesh/config.json").write_text(json.dumps({"budgets": budgets}), encoding="utf-8")
    if limit == "window":
        record_started(store, "controlled-window", {})
        record_task_context(store, "controlled-window", TASK, {})
    if limit == "incomplete_retry":
        pool.adapters["claude"].response = "Review in progress"
        assert _run(role_rig) == EvidenceStatus.CAPACITY
    else:
        assert _run(role_rig) == EvidenceStatus.PASSED
        assert _run(role_rig) == EvidenceStatus.CAPACITY
    assert len(pool.adapters["claude"].calls) == 1 and not pool.adapters["grok"].calls
    payload = json.loads(store.conn.execute("SELECT payload FROM evidence WHERE kind='REVIEW' ORDER BY rowid DESC LIMIT 1").fetchone()[0])
    assert payload["review_infrastructure_failure"] == "budget_exhausted"
    assert "budget_exhausted" in payload["review_budget_reason"]
    assert not _gate(role_rig).allowed


def test_each_fallback_is_counted_once_and_usage_does_not_leak(role_rig):
    from stagemesh.efficiency import Usage, note_call_usage, provider_calls

    _, store, _, _, pool, _, _ = role_rig
    first = pool.adapters["claude"]
    first.response = '{"decision":"INFRASTRUCTURE_FAILURE","reason":"quota_rate_limit"}'
    original = first.review_candidate

    def reported(*args):
        note_call_usage(Usage(input=100, output=10))
        return original(*args)

    first.review_candidate = reported
    assert _run(role_rig) == EvidenceStatus.PASSED
    calls = provider_calls(store, TASK)
    assert [(c["provider"], c["outcome"]) for c in calls] == [("claude", "failed"), ("grok", "succeeded")]
    assert calls[0]["usage"]["input"] == 100 and calls[0]["usage"]["output"] == 10
    assert calls[1]["usage"]["reported"] is False and calls[1]["usage"]["input"] is None


def test_two_mechanical_refreshes_keep_origin_but_need_new_validation_and_roles(tmp_path):
    import sys

    from test_provider_pool import TASK as POOL_TASK
    from test_provider_pool import Rig

    from stagemesh.review_identity import record_implementation_derivation
    from stagemesh.validation import Validator

    rig = Rig(tmp_path, {"codex": "ok", "claude": "ok", "grok": "ok"}, contract={
        "objective": "change the task document", "allowed_files": ["docs/**"],
        "required_tests": [{"name": "changed-document", "command": [sys.executable, "-c",
            "from pathlib import Path; assert Path('docs/a.md').read_text().startswith('by ok')"]}],
    })
    store, project = rig.store, rig.project
    policy = AdverseReviewPolicy()
    reviewer = Reviewer(review_pool=rig.pool, require_independent=True, separate_roles=True, adverse_policy=policy)
    try:
        rig.tick(3)  # PLAN, actual implementation, actual validation
        original = store.latest_candidate(POOL_TASK)["sha"]
        bound = contract_for_candidate(store, POOL_TASK, original, project)

        def review(sha):
            return reviewer.review(store, POOL_TASK, sha, project)

        def gate(sha):
            return adverse_gate(store, POOL_TASK, sha, bound.digest, policy)

        assert review(original) == review(original) == EvidenceStatus.PASSED
        frozen = implementation_identity(store, POOL_TASK, original)
        current = original
        rig.git.run("checkout", "--detach", original)
        for kind in ["reattribution", "reconstruction"]:
            rig.git.run("commit", "--allow-empty", "-qm", "controlled mechanical replacement")
            replacement = rig.git.head()
            store.add_candidate(POOL_TASK, replacement, "codex", durable_handoff=True)
            store.bind_contract(POOL_TASK, replacement, bound.baseline_sha, bound.version, bound.digest, bound.canonical_json)
            assert record_implementation_derivation(store, POOL_TASK, current, replacement, kind)
            assert implementation_identity(store, POOL_TASK, replacement) == frozen
            assert not gate(replacement).allowed
            assert not store.has_bound_evidence(POOL_TASK, replacement, EvidenceKind.VALIDATION, bound.digest)
            assert not store.has_bound_evidence(POOL_TASK, replacement, EvidenceKind.REVIEW, bound.digest)
            assert Validator().validate(store, POOL_TASK, replacement, project) == EvidenceStatus.PASSED
            assert review(replacement) == EvidenceStatus.PASSED and not gate(replacement).allowed
            assert review(replacement) == EvidenceStatus.PASSED and gate(replacement).allowed
            current = replacement
        assert store.conn.execute("SELECT COUNT(*) FROM executions WHERE kind='IMPLEMENTATION'").fetchone()[0] == 1
        store.conn.execute("UPDATE executions SET status='RUNNING' WHERE id=?", (frozen["execution_ids"][0],))
        store.conn.commit()
        assert implementation_identity(store, POOL_TASK, current) is None and not gate(current).allowed
    finally:
        store.close()


@pytest.mark.parametrize("problem", ["cycle", "unknown_kind", "kind_not_string", "wrong_digest", "wrong_actor", "missing_origin"])
def test_invalid_mechanical_lineage_is_unavailable(role_rig, problem):
    from stagemesh.review_identity import IMPLEMENTATION_DERIVATION

    _, store, original, _, _, _, _ = role_rig
    digest = implementation_identity(store, TASK, original)["command_digest"]
    derived = "a" * 40
    store.add_candidate(TASK, derived, "grok" if problem == "wrong_actor" else "codex", durable_handoff=True)
    payload = {"task_id": TASK, "from_candidate": original, "candidate_sha": derived, "kind": "rebase", "command_digest": digest}
    if problem == "cycle":
        other = "b" * 40
        store.add_candidate(TASK, other, "codex", durable_handoff=True)
        payload["from_candidate"] = other
        store.add_audit_event(IMPLEMENTATION_DERIVATION, {**payload, "candidate_sha": other, "from_candidate": derived})
    elif problem == "unknown_kind":
        payload["kind"] = "provider_rewrite"
    elif problem == "kind_not_string":
        payload["kind"] = ["rebase"]
    elif problem == "wrong_digest":
        payload["command_digest"] = "0" * 64
    elif problem == "missing_origin":
        store.conn.execute("DELETE FROM audit_events WHERE event_type=?", (IMPLEMENTATION_IDENTITY,))
        store.conn.commit()
    store.add_audit_event(IMPLEMENTATION_DERIVATION, payload)
    assert implementation_identity(store, TASK, derived) is None


@pytest.mark.parametrize("shape", ["diamond", "overlong"])
def test_duplicate_lineage_has_bounded_resolution_work(role_rig, shape):
    from stagemesh.review_identity import IMPLEMENTATION_DERIVATION

    _, store, original, _, _, _, _ = role_rig
    frozen = implementation_identity(store, TASK, original)
    previous = [original]
    nodes = 1
    for layer in range(20 if shape == "diamond" else 35):
        current = []
        for side in range(2 if shape == "diamond" else 1):
            sha = f"{1000 + layer * 2 + side:040x}"
            store.add_candidate(TASK, sha, "codex", durable_handoff=True)
            nodes += 1
            for parent in previous:
                for _duplicate in range(2):
                    store.add_audit_event(IMPLEMENTATION_DERIVATION, {
                        "task_id": TASK, "from_candidate": parent, "candidate_sha": sha,
                        "kind": "rebase", "command_digest": frozen["command_digest"],
                    })
            current.append(sha)
        previous = current
    queries = []
    store.conn.set_trace_callback(lambda sql: queries.append(1) if sql.lstrip().upper().startswith("SELECT") else None)
    try:
        identity = implementation_identity(store, TASK, previous[0])
    finally:
        store.conn.set_trace_callback(None)
    assert identity == (frozen if shape == "diamond" else None)
    assert len(queries) <= 4 * nodes + 4  # query count bounds work; no wall-clock benchmark or provider calls


@pytest.mark.parametrize("conflict", [False, True])
def test_real_reconstruction_preserves_origin_only_after_success(tmp_path, conflict):
    from test_provider_pool import TASK as POOL_TASK
    from test_provider_pool import Rig

    from stagemesh.concurrency import IntegrationLock
    from stagemesh.review_identity import IMPLEMENTATION_DERIVATION
    from stagemesh.serialized_integration import SerializedIntegrator

    rig = Rig(tmp_path, {"codex": "ok", "claude": "ok", "grok": "ok"})
    store = rig.store
    try:
        rig.git.run("checkout", "-b", "historical-baseline")
        (rig.project / "historical.txt").write_text("side history\n", encoding="utf-8")
        rig.git.run("add", "--", "historical.txt")
        rig.git.run("commit", "-qm", "historical baseline")
        rig.tick(3)  # actual implementation on side history and validation
        original = store.latest_candidate(POOL_TASK)["sha"]
        frozen = implementation_identity(store, POOL_TASK, original)
        assert frozen is not None
        rig.git.run("checkout", "integration")
        (rig.project / ("docs/a.md" if conflict else "current.txt")).write_text("current tip\n", encoding="utf-8")
        rig.git.run("add", "--", "docs/a.md" if conflict else "current.txt")
        rig.git.run("commit", "-qm", "current integration tip")
        tip = rig.git.head()
        integrator = SerializedIntegrator("refs/heads/integration", True, IntegrationLock(rig.project / ".stagemesh/identity-integration.lock"))
        outcome = integrator.reconstruct_onto_current_tip(store, POOL_TASK, original, rig.project)
        applied = outcome[0]
        lineage = store.conn.execute("SELECT payload FROM audit_events WHERE event_type=?", (IMPLEMENTATION_DERIVATION,)).fetchall()
        assert applied is not conflict, outcome
        assert rig.ref("integration") == tip  # reconstruction does not integrate anything
        if conflict:
            assert not lineage and store.latest_candidate(POOL_TASK)["sha"] == original
        else:
            replacement = store.latest_candidate(POOL_TASK)["sha"]
            assert replacement != original and implementation_identity(store, POOL_TASK, replacement) == frozen
            assert len(lineage) == 1
            assert not store.conn.execute("SELECT 1 FROM evidence WHERE task_id=? AND candidate_sha=?", (POOL_TASK, replacement)).fetchone()
            assert store.get_task(POOL_TASK)["stage"] == Stage.VALIDATE
        assert store.conn.execute("SELECT COUNT(*) FROM executions WHERE kind='IMPLEMENTATION'").fetchone()[0] == 1
    finally:
        store.close()


# --- operator recovery of a legacy candidate's implementer identity ---------------------------------


@pytest.fixture
def legacy_rig(role_rig):
    _, store, _candidate, _, pool, _, _ = role_rig
    executable = str(Path(sys.executable).resolve(strict=True))
    pool.adapters["codex"].command = (executable, "codex")
    execution = store.conn.execute("SELECT id FROM executions WHERE kind='IMPLEMENTATION'").fetchone()["id"]
    store.conn.execute("UPDATE executions SET executable=? WHERE id=?", (executable, execution))
    store.conn.execute("DELETE FROM audit_events WHERE event_type=?", (IMPLEMENTATION_IDENTITY,))
    store.conn.commit()
    return role_rig, execution, list(pool.adapters.values())


def _recover(rig, execution_id, adapters, **overrides):
    from stagemesh.operator_actions import recover_implementation_identity

    _, store, candidate, *_ = rig
    args = {"task": TASK, "candidate": candidate, "execution": execution_id, "reason": "operator inspected legacy run"}
    args.update(overrides)
    return recover_implementation_identity(store, args["task"], args["candidate"], args["execution"], args["reason"], adapters)


def test_recovered_legacy_identity_is_audited_and_review_stays_independent(legacy_rig):
    rig, execution, adapters = legacy_rig
    _, store, candidate, _, pool, _, _ = rig
    assert implementation_identity(store, TASK, candidate) is None and _run(rig) == EvidenceStatus.CAPACITY
    before = tuple(store.conn.execute("SELECT * FROM candidates WHERE sha=?", (candidate,)).fetchone())
    report = _recover(rig, execution, adapters)
    assert report["recovered"] and report["provider_invoked"] is False
    assert all(not adapter.calls for adapter in adapters)
    assert not _gate(rig).allowed
    identity = implementation_identity(store, TASK, candidate)
    assert identity["provider"] == "codex" and identity["execution_ids"] == [execution]
    audit = store.conn.execute("SELECT payload FROM audit_events WHERE event_type='candidate.implementation_identity_reconstructed'").fetchall()
    assert len(audit) == 1 and "controlled-review" not in audit[0]["payload"] and "operator inspected" in audit[0]["payload"]
    assert _run(rig) == EvidenceStatus.PASSED
    assert len(pool.adapters["claude"].calls) == 1 and not pool.adapters["grok"].calls
    assert not _gate(rig).allowed
    assert _run(rig) == EvidenceStatus.PASSED and _gate(rig).allowed
    assert len(pool.adapters["claude"].calls) == len(pool.adapters["grok"].calls) == 1
    assert not pool.adapters["codex"].calls
    assert tuple(store.conn.execute("SELECT * FROM candidates WHERE sha=?", (candidate,)).fetchone()) == before


def test_repeated_recovery_is_idempotent(legacy_rig):
    rig, execution, adapters = legacy_rig
    _, store, _candidate, *_ = rig
    assert _recover(rig, execution, adapters)["recovered"]
    count = store.conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    execution_row = tuple(store.conn.execute("SELECT * FROM executions WHERE id=?", (execution,)).fetchone())
    assert not _recover(rig, execution, adapters)["recovered"]
    assert store.conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == count
    assert tuple(store.conn.execute("SELECT * FROM executions WHERE id=?", (execution,)).fetchone()) == execution_row


@pytest.mark.parametrize("problem", [
    "wrong_execution", "wrong_task", "wrong_candidate", "wrong_status", "wrong_kind", "wrong_actor", "wrong_executable",
    "no_executable", "no_reason", "unconfigured_provider", "missing_command", "ambiguous", "conflicting", "unresolved",
])
def test_recovery_fails_closed_on_bad_evidence(legacy_rig, problem):
    from stagemesh.operator_actions import OperatorActionError

    rig, execution, adapters = legacy_rig
    _, store, candidate, *_ = rig
    overrides = {}
    if problem == "wrong_execution":
        overrides["execution"] = "missing-execution"
    elif problem == "wrong_task":
        overrides["task"] = "T-other"
    elif problem == "wrong_candidate":
        overrides["candidate"] = "0" * 40
    elif problem == "no_reason":
        overrides["reason"] = " "
    elif problem in {"wrong_status", "wrong_kind", "wrong_actor", "wrong_executable", "no_executable"}:
        column, value = {"wrong_status": ("status", "FAILED"), "wrong_kind": ("kind", "REVIEW"), "wrong_actor": ("actor", "claude"),
                         "wrong_executable": ("executable", "other.exe"), "no_executable": ("executable", None)}[problem]
        store.conn.execute(f"UPDATE executions SET {column}=? WHERE id=?", (value, execution))
    elif problem == "unconfigured_provider":
        adapters = [a for a in adapters if a.name != "codex"]
    elif problem == "missing_command":
        adapters[0].command = ()
    elif problem == "ambiguous":
        other = store.start_execution(task_id=TASK, claim_id=None, kind=ExecutionKind.IMPLEMENTATION, candidate_sha=candidate, actor="codex")
        store.finish_execution(other, ExecutionStatus.SUCCEEDED, candidate)
    elif problem == "conflicting":
        record_implementation_identity(store, TASK, candidate, execution, command_snapshot("codex", ("other-command",)))
    else:  # unresolved identity evidence of any kind, even if it does not resolve today
        store.add_audit_event(IMPLEMENTATION_IDENTITY, {"task_id": TASK, "candidate_sha": candidate, "provider": "codex"})
    store.conn.commit()
    events = store.conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    with pytest.raises(OperatorActionError):
        _recover(rig, execution, adapters, **overrides)
    assert store.conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == events


def recorded_repair_lineage(tmp_path, *, not_started=False):
    """Real durable operations, synthetic process identity, no subprocess."""
    from test_provider_operations import inputs, repair_allowance, reserve

    from stagemesh.provider_operations import bind_process, cancel_unstarted, finish_attempt

    store = Store(tmp_path / 'lineage.db')
    store.migrate()
    store.upsert_task('work', source='github', source_id='1')
    # Absolute identities belong to process doubles; no executable is launched.
    executables = {name: str(tmp_path / (name + '.exe')) for name in ('first', 'second', 'repair')}
    first = reserve(store)
    if not_started:
        cancel_unstarted(store, first, result='provider_unavailable')
    else:
        bind_process(store, first, pid=123, process_create_time=1.0, boot_id='synthetic', executable=executables['first'])
        finish_attempt(store, first, ExecutionStatus.FAILED, result='synthetic failure after start')
    second = reserve(store, provider='second')
    bind_process(store, second, pid=124, process_create_time=2.0, boot_id='synthetic', executable=executables['second'])
    store.add_candidate('1', 'd' * 40, 'second', True)
    finish_attempt(store, second, ExecutionStatus.SUCCEEDED, candidate_sha='d' * 40)
    record_implementation_identity(store, '1', 'd' * 40, second.execution_id,
                                   command_snapshot('second', ['second', '--synthetic']))
    claim = repair_allowance(store, 'd' * 40)
    repair = reserve(store, inputs(candidate_sha='d' * 40), provider='repair', claim=claim)
    bind_process(store, repair, pid=125, process_create_time=3.0, boot_id='synthetic', executable=executables['repair'])
    store.add_candidate('1', 'e' * 40, 'repair', True)
    finish_attempt(store, repair, ExecutionStatus.SUCCEEDED, candidate_sha='e' * 40)
    record_implementation_identity(store, '1', 'e' * 40, repair.execution_id,
                                   command_snapshot('repair', ['repair', '--synthetic']))
    return store


@pytest.mark.parametrize('provider', ['first', 'second', 'repair', 'FIRST'])
def test_recorded_lineage_allows_same_provider_with_distinct_command_identity(tmp_path, provider):
    from stagemesh.review_identity import require_independent_implementation_lineage
    with closing(recorded_repair_lineage(tmp_path)) as store:
        # Provider names are routing labels; a distinct command/model identity is independently reviewable.
        assert implementation_identity(store, '1', 'e' * 40)['provider'] == 'repair'
        proof = require_independent_implementation_lineage(store, '1', 'e' * 40, command_snapshot(provider, ['new-command']))
        assert proof['providers'] == ['first', 'repair', 'second']


def test_recorded_lineage_rejects_same_command_identity_even_under_same_provider(tmp_path):
    from stagemesh.provider_operations import OperationRefusal
    from stagemesh.review_identity import require_independent_implementation_lineage
    with closing(recorded_repair_lineage(tmp_path)) as store:
        with pytest.raises(OperationRefusal, match='operation_review_not_independent'):
            require_independent_implementation_lineage(
                store, '1', 'e' * 40, command_snapshot('first', ['first', '--synthetic'])
            )


def test_recorded_lineage_retains_failed_attempt_and_mechanical_ancestors_after_reopen(tmp_path):
    from stagemesh.review_identity import (
        record_implementation_derivation,
        require_independent_implementation_lineage,
    )
    store = recorded_repair_lineage(tmp_path)
    store.add_candidate('1', 'f' * 40, 'repair', True)
    assert record_implementation_derivation(store, '1', 'e' * 40, 'f' * 40, 'rebase')
    reviewer = command_snapshot('independent', ['independent'])
    proof = require_independent_implementation_lineage(store, '1', 'f' * 40, reviewer)
    assert proof['providers'] == ['first', 'repair', 'second']
    assert sorted(o['status'] for o in proof['lineage_origins']) == ['FAILED', 'SUCCEEDED', 'SUCCEEDED']
    store.close()
    with closing(Store(tmp_path / 'lineage.db')) as reopened:
        assert require_independent_implementation_lineage(reopened, '1', 'f' * 40, reviewer) == proof


def test_recorded_lineage_excludes_only_proven_unstarted_attempt(tmp_path):
    from stagemesh.review_identity import require_independent_implementation_lineage
    with closing(recorded_repair_lineage(tmp_path, not_started=True)) as store:
        proof = require_independent_implementation_lineage(store, '1', 'e' * 40, command_snapshot('first', ['first', '--synthetic']))
        assert proof['providers'] == ['repair', 'second']


def test_recorded_lineage_rejects_alias_of_failed_contributor(tmp_path):
    from stagemesh.provider_operations import OperationRefusal
    from stagemesh.review_identity import require_independent_implementation_lineage
    with closing(recorded_repair_lineage(tmp_path)) as store:
        reviewer = command_snapshot('renamed', ['new'], aliases=[['first', '--synthetic']])
        with pytest.raises(OperationRefusal, match='operation_review_not_independent'):
            require_independent_implementation_lineage(store, '1', 'e' * 40, reviewer)


@pytest.mark.parametrize('corruption', ['missing_parent', 'duplicate', 'foreign', 'cycle', 'operation', 'unknown', 'erased_history', 'erased_authorization', 'empty_qualification', 'unknown_qualification'])
def test_recorded_lineage_corruption_fails_closed(tmp_path, corruption):
    import json

    from stagemesh.provider_operations import OperationRefusal
    from stagemesh.review_identity import (
        IMPLEMENTATION_DERIVATION,
        require_independent_implementation_lineage,
    )
    with closing(recorded_repair_lineage(tmp_path)) as store:
        row = store.conn.execute('SELECT id,payload FROM audit_events WHERE event_type=? ORDER BY rowid LIMIT 1', (IMPLEMENTATION_IDENTITY,)).fetchone()
        if corruption == 'missing_parent':
            store.conn.execute('DELETE FROM audit_events WHERE id=?', (row['id'],))
        elif corruption == 'duplicate':
            store.add_audit_event(IMPLEMENTATION_IDENTITY, json.loads(row['payload']))
        elif corruption == 'foreign':
            payload = json.loads(row['payload'])
            store.upsert_task('foreign work', source='github', source_id='foreign')
            store.conn.execute('UPDATE executions SET task_id=? WHERE id=?', ('foreign', payload['execution_id']))
        elif corruption == 'cycle':
            store.add_audit_event(IMPLEMENTATION_DERIVATION, {
                'task_id': '1', 'candidate_sha': 'e' * 40, 'from_candidate': 'e' * 40,
                'kind': 'rebase', 'command_digest': command_snapshot('repair', ['repair', '--synthetic'])['command_digest'],
            })
        elif corruption in {'empty_qualification', 'unknown_qualification'}:
            store.conn.execute("DELETE FROM audit_events WHERE event_type IN ('provider.operation', 'provider.operation_authorized')")
            store.conn.execute("DELETE FROM task_remediations WHERE task_id='1'")
            store.add_audit_event('provider.dispatch_qualification', {'task_id': '1', 'inputs': {} if corruption == 'empty_qualification' else {'role': 'unknown'}})
        elif corruption in {'erased_history', 'erased_authorization'}:
            store.conn.execute("DELETE FROM audit_events WHERE event_type='provider.operation'")
            if corruption == 'erased_authorization':
                store.conn.execute("DELETE FROM audit_events WHERE event_type='provider.operation_authorized'")
        elif corruption == 'unknown':
            store.conn.execute("DELETE FROM audit_events WHERE event_type='provider.operation' AND json_extract(payload, '$.event')='terminal'")
        else:
            store.conn.execute("UPDATE audit_events SET payload='{}' WHERE event_type='provider.operation_authorized'")
        store.conn.commit()
        with pytest.raises(OperationRefusal):
            require_independent_implementation_lineage(store, '1', 'e' * 40, command_snapshot('independent', ['independent']))


@pytest.mark.parametrize('origin', ['first', 'second', 'repair'])
def test_recorded_lineage_allows_shared_executable_with_distinct_command_identity(tmp_path, origin):
    from stagemesh.review_identity import require_independent_implementation_lineage

    with closing(recorded_repair_lineage(tmp_path)) as store:
        proof = require_independent_implementation_lineage(store, '1', 'e' * 40,
            command_snapshot('different', ['different', '--review-model']),
            executable=str(tmp_path / (origin + '.exe')), require_executable=True)
        assert proof['reviewer_executable'] == str(tmp_path / (origin + '.exe'))


def test_recorded_lineage_preserves_distinct_executable_provenance_after_reopen(tmp_path):
    from stagemesh.review_identity import require_independent_implementation_lineage

    store = recorded_repair_lineage(tmp_path)
    store.close()
    with closing(Store(tmp_path / 'lineage.db')) as store:
        proof = require_independent_implementation_lineage(store, '1', 'e' * 40,
            command_snapshot('different', ['different']), executable=str(tmp_path / 'review.exe'), require_executable=True)
        assert len(proof['executable_origins']) == 3
        assert proof['account_identity'] == proof['publisher_identity'] == 'NOT_VERIFIED'


@pytest.mark.parametrize('executable', [None, '', 'relative.exe'])
def test_protected_lineage_requires_current_executable_identity(tmp_path, executable):
    from stagemesh.provider_operations import OperationRefusal
    from stagemesh.review_identity import require_independent_implementation_lineage

    with closing(recorded_repair_lineage(tmp_path)) as store, pytest.raises(OperationRefusal, match='operation_review_identity_unverified'):
        require_independent_implementation_lineage(store, '1', 'e' * 40,
            command_snapshot('different', ['different']), executable=executable, require_executable=True)


@pytest.mark.parametrize('missing', [None, '', 'relative.exe'])
def test_protected_legacy_origin_requires_recorded_executable(tmp_path, missing):
    from stagemesh.provider_operations import OperationRefusal
    from stagemesh.review_identity import require_independent_implementation_lineage

    with closing(Store(tmp_path / 'legacy-executable.db')) as store:
        store.migrate()
        store.upsert_task('work', source='github', source_id='1')
        candidate = 'd' * 40
        execution = store.start_execution(task_id='1', claim_id=None, kind=ExecutionKind.IMPLEMENTATION, candidate_sha=candidate, actor='builder')
        store.conn.execute('UPDATE executions SET executable=? WHERE id=?', (missing, execution))
        store.conn.commit()
        store.finish_execution(execution, ExecutionStatus.SUCCEEDED, candidate)
        store.add_candidate('1', candidate, 'builder', True)
        record_implementation_identity(store, '1', candidate, execution, command_snapshot('builder', ['builder']))
        assert implementation_identity(store, '1', candidate)['provider'] == 'builder'
        with pytest.raises(OperationRefusal, match='operation_review_identity_unverified'):
            require_independent_implementation_lineage(store, '1', candidate, command_snapshot('reviewer', ['reviewer']),
                executable=str(tmp_path / 'reviewer.exe'), require_executable=True)


@pytest.mark.parametrize('corruption', ['digest', 'task', 'inputs', 'command', 'version'])
def test_executable_qualification_must_match_recorded_origin(tmp_path, corruption):
    from stagemesh import provider_operations as operations
    from stagemesh.review_identity import require_independent_implementation_lineage

    with closing(recorded_repair_lineage(tmp_path)) as store:
        intent = next(row for row in operations._history(store) if row['event'] == 'intent')
        proof = {'version': 1, 'task_id': '1', 'execution_id': intent['execution_id'],
                 'intent_digest': intent['digest'], 'operation_digest': intent['operation_digest'],
                 'inputs': intent['inputs'], 'command': intent['command'], 'provider': intent['command']['provider'],
                 'capability': 'code', 'status': 'PASS', 'executable': str(tmp_path / 'first.exe')}
        if corruption == 'task':
            proof['task_id'] = 'foreign'
        elif corruption == 'inputs':
            proof['inputs'] = {}
        elif corruption == 'command':
            proof['command'] = command_snapshot('other', ['other'])
        elif corruption == 'version':
            proof['version'] = True
        proof['receipt_digest'] = operations._digest(proof) if corruption != 'digest' else 'f' * 64
        store.add_audit_event('provider.dispatch_qualification', proof)
        with pytest.raises(operations.OperationRefusal, match='operation_review_identity_unverified'):
            require_independent_implementation_lineage(store, '1', 'e' * 40, command_snapshot('reviewer', ['reviewer']),
                executable=str(tmp_path / 'reviewer.exe'), require_executable=True)


def test_recorded_executable_hardlink_alias_does_not_override_distinct_command_identity(tmp_path):
    import os

    from stagemesh.review_identity import require_independent_implementation_lineage

    original = tmp_path / 'first.exe'
    original.write_bytes(b'synthetic binary identity; never executed')
    alias = tmp_path / 'different.exe'
    os.link(original, alias)
    with closing(recorded_repair_lineage(tmp_path)) as store:
        proof = require_independent_implementation_lineage(
            store, '1', 'e' * 40, command_snapshot('different', ['different']),
            executable=str(alias), require_executable=True
        )
        assert proof['reviewer_executable'] == str(alias)
