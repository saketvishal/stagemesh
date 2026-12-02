"""Adversarial boundaries for typed data and immutable decision-source identity."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from stagemesh.approved_decisions import (
    ApprovedDecisionError,
    match_decision,
    parse_decision_document,
    read_decision_source,
)


def document(kind: str = "boolean", value: object = True) -> dict:
    scope = dict(change_ids=["caller-schema"], task_types=["python-api"])
    return dict(
        version=1,
        schemas=[
            dict(
                key="role.schema",
                requirement_id="REQ-5",
                question="Use the supplied schema?",
                value_type=kind,
                applies_to=scope,
            )
        ],
        facts=[
            dict(
                key="role.schema",
                requirement_id="REQ-5",
                value=value,
                applies_to=copy.deepcopy(scope),
            )
        ],
    )


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("boolean", False),
        ("integer", 0),
        ("integer", -12),
        ("string", ""),
        ("string", "é" * 1000),
        ("string_list", ["a", "b"]),
    ],
)
def test_exact_typed_values_roundtrip_without_coercion(kind, value):
    parsed = parse_decision_document(json.dumps(document(kind, value)))
    schema, fact = match_decision(parsed, "role.schema", "REQ-5", "caller-schema", "python-api")
    assert schema.value_type == kind
    assert fact.payload()["value"] == value
    assert parse_decision_document(parsed.canonical_json) == parsed


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("boolean", 1),
        ("boolean", "true"),
        ("integer", True),
        ("integer", 1.0),
        ("string", {}),
        ("string", "a" * 1001),
        ("string", "\ud800"),
        ("string_list", []),
        ("string_list", [""]),
        ("string_list", ["  "]),
        ("string_list", ["a", "a"]),
        ("string_list", [1]),
        ("string_list", ["x"] * 101),
    ],
)
def test_invalid_values_fail_closed(kind, value):
    with pytest.raises(ApprovedDecisionError):
        parse_decision_document(json.dumps(document(kind, value)))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("version",), True),
        (("version",), 2),
        (("approved",), True),
        (("schemas", 0, "source"), "approved"),
        (("facts", 0, "revision"), "a" * 40),
        (("facts", 0, "applies_to", "all"), True),
        (("facts", 0, "requirement_id"), "REQ-6"),
        (("facts", 0, "key"), "another"),
        (("schemas", 0, "value_type"), "object"),
        (("facts", 0, "applies_to", "change_ids"), []),
        (("facts", 0, "applies_to", "change_ids"), ["caller-schema", "caller-schema"]),
        (("facts", 0, "applies_to", "task_types"), ["anything"]),
        (("facts", 0, "applies_to", "change_ids"), ["other"]),
        (("schemas", 0, "key"), "role/schema"),
        (("schemas", 0, "question"), " "),
    ],
)
def test_malformed_records_are_not_answers(path, value):
    data = document()
    target = data
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    with pytest.raises(ApprovedDecisionError):
        parse_decision_document(json.dumps(data))


@pytest.mark.parametrize("field", ["schemas", "facts"])
def test_duplicate_decision_keys_are_ambiguous(field):
    data = document()
    data[field].append(copy.deepcopy(data[field][0]))
    with pytest.raises(ApprovedDecisionError, match="decision_duplicate_key"):
        parse_decision_document(json.dumps(data))


def test_absent_value_is_not_an_answer():
    data = document()
    del data["facts"][0]["value"]
    with pytest.raises(ApprovedDecisionError):
        parse_decision_document(json.dumps(data))


@pytest.mark.parametrize(
    "text",
    [
        '{"version":1,"version":1,"schemas":[],"facts":[]}',
        '{"version":1,"schemas":[],"facts":[],"x":NaN}',
        "[]",
        "{",
    ],
)
def test_duplicate_json_fields_and_non_json_values_are_rejected(text):
    with pytest.raises(ApprovedDecisionError):
        parse_decision_document(text)


@pytest.mark.parametrize(
    ("key", "requirement", "change", "task_type"),
    [
        ("wrong", "REQ-5", "caller-schema", "python-api"),
        ("role.schema", "wrong", "caller-schema", "python-api"),
        ("role.schema", "REQ-5", "wrong", "python-api"),
        ("role.schema", "REQ-5", "caller-schema", "ui-browser"),
    ],
)
def test_request_must_match_every_dimension(key, requirement, change, task_type):
    with pytest.raises(ApprovedDecisionError, match="decision_unanswered"):
        match_decision(
            parse_decision_document(json.dumps(document())), key, requirement, change, task_type
        )


def test_missing_fact_remains_unanswered():
    data = document()
    data["facts"] = []
    with pytest.raises(ApprovedDecisionError, match="decision_unanswered"):
        match_decision(
            parse_decision_document(json.dumps(data)),
            "role.schema",
            "REQ-5",
            "caller-schema",
            "python-api",
        )


def test_complete_canonical_document_budget():
    data = document("string", "x" * 1000)
    schema, fact = data["schemas"][0], data["facts"][0]
    data["schemas"] = [dict(schema, key=f"key-{i}") for i in range(60)]
    data["facts"] = [dict(fact, key=f"key-{i}") for i in range(60)]
    with pytest.raises(ApprovedDecisionError, match="decision_document_over_budget"):
        parse_decision_document(json.dumps(data))


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, text=True, capture_output=True
    ).stdout.strip()


@pytest.fixture
def source_repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    path = tmp_path / "decisions.json"
    path.write_text(json.dumps(document("string", "é")), encoding="utf-8")
    (tmp_path / "decisions.data").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "spec.md").write_text("Approved prose; not a typed answer.", encoding="utf-8")
    git(tmp_path, "add", "decisions.json", "decisions.data", "spec.md")
    git(tmp_path, "commit", "-qm", "Approved fixture")
    return tmp_path, git(tmp_path, "rev-parse", "HEAD")


def test_mutable_working_copy_cannot_replace_frozen_answer(source_repo):
    root, revision = source_repo
    (root / "decisions.json").write_text(
        json.dumps(document("string", "changed")), encoding="utf-8"
    )
    source = read_decision_source(root, "decisions.json", revision)
    answer = source.resolve("role.schema", "REQ-5", "caller-schema", "python-api")
    assert answer["fact"]["value"] == "é"
    assert answer["source"] == dict(
        path="decisions.json",
        revision=revision,
        blob_sha=git(root, "rev-parse", f"{revision}:decisions.json"),
    )
    payload = {key: answer[key] for key in ("fact", "schema", "source")}
    assert (
        answer["fact_digest"]
        == hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
        ).hexdigest()
    )


@pytest.mark.parametrize(
    ("path", "revision_kind"),
    [
        ("decisions.json", "branch"),
        ("../decisions.json", "full"),
        ("*.json", "full"),
        ("absent.json", "full"),
        ("decisions.json", "missing"),
    ],
)
def test_source_requires_literal_present_blob_and_exact_commit(source_repo, path, revision_kind):
    root, revision = source_repo
    if revision_kind == "branch":
        revision = "HEAD"
    elif revision_kind == "missing":
        revision = "0" * 40
    with pytest.raises(ApprovedDecisionError):
        read_decision_source(root, path, revision)


def test_git_symlink_is_not_approved_decision_data(source_repo):
    root, _ = source_repo
    blob = subprocess.run(
        ["git", "-C", str(root), "hash-object", "-w", "--stdin"],
        input="decisions.json",
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    git(root, "update-index", "--add", "--cacheinfo", f"120000,{blob},link.json")
    git(root, "commit", "-qm", "Synthetic link")
    with pytest.raises(ApprovedDecisionError, match="decision_source_not_regular_blob"):
        read_decision_source(root, "link.json", git(root, "rev-parse", "HEAD"))


@pytest.fixture
def approved_repo(source_repo, request):
    from stagemesh.contracts import bind_contract
    from stagemesh.persistence import Store

    root, revision = source_repo
    (root / "stagemesh.contract.json").write_text(
        json.dumps(
            dict(
                objective="Use approved caller schema",
                spec_refs=getattr(request, "param", ["decisions.json"]),
            )
        )
    )
    store = Store(root / "state.db")
    store.migrate()
    task = store.upsert_task("decision", source="github", source_id="5")
    store.set_task_baseline(task, revision)
    bound = bind_contract(root, task, baseline_sha=revision)
    store.bind_task_contract(task, revision, bound.version, bound.digest, bound.canonical_json)
    yield root, revision, store, task
    store.close()


def resolve(fixture, **changes):
    from stagemesh.approved_decisions import resolve_approved_decision

    root, _, store, task = fixture
    args = dict(
        key="role.schema", requirement="REQ-5", change="caller-schema", task_type="python-api"
    )
    args.update(changes)
    return resolve_approved_decision(root, store, task, **args)


def test_unconfigured_task_uses_approved_baseline_and_bound_refs(approved_repo):
    root, revision, _, _ = approved_repo
    (root / "decisions.json").write_text(json.dumps(document("string", "new")))
    git(root, "add", "decisions.json")
    git(root, "commit", "-qm", "Later unapproved decision")
    answer = resolve(approved_repo)
    assert answer["fact"]["value"] == "é"
    assert answer["source"]["revision"] == revision


def test_mutable_contract_cannot_add_decision_authority(approved_repo):
    root, _, _, _ = approved_repo
    (root / "stagemesh.contract.json").write_text(
        json.dumps(dict(objective="Use approved caller schema", spec_refs=["unapproved.json"]))
    )
    with pytest.raises(ApprovedDecisionError, match="decision_contract_changed"):
        resolve(approved_repo)


@pytest.mark.parametrize("pin", ["matching", "conflicting"])
def test_approved_dependency_pin_must_agree_with_frozen_revision(approved_repo, pin):
    _, revision, store, _ = approved_repo
    commit = revision if pin == "matching" else "a" * 40
    store.cache_source(
        "github",
        "5",
        {"satisfied_dependencies": [dict(task_id="4", kind="approved_merged_spec", commit=commit)]},
        "OPEN",
    )
    store.cache_source("github", "4", {"github_file_scope": ["decisions.json"]}, "CLOSED")
    if pin == "matching":
        assert resolve(approved_repo)["source"]["revision"] == revision
    else:
        with pytest.raises(ApprovedDecisionError, match="decision_dependency_pin_conflict"):
            resolve(approved_repo)


def test_unknown_dependency_scope_does_not_silently_drop_its_pin(approved_repo):
    _, revision, store, _ = approved_repo
    store.cache_source(
        "github",
        "5",
        {
            "satisfied_dependencies": [
                dict(task_id="4", kind="approved_merged_spec", commit="a" * 40)
            ]
        },
        "OPEN",
    )
    with pytest.raises(ApprovedDecisionError, match="decision_dependency_pin_conflict"):
        resolve(approved_repo)


@pytest.mark.parametrize(
    "refresh", ["task_cache", "dependency_scope", "no_prior_edge", "legacy_cache"]
)
def test_refresh_cannot_erase_or_reclassify_approved_pin(approved_repo, refresh):
    from stagemesh.task_sources import DiscoveredTask, sync_source

    root, _, store, task = approved_repo
    (root / "decisions.json").write_text(json.dumps(document("string", "later")))
    git(root, "add", "decisions.json")
    git(root, "commit", "-qm", "Another approved revision")
    pin = git(root, "rev-parse", "HEAD")
    cached = {
        "satisfied_dependencies": [dict(task_id="4", kind="approved_merged_spec", commit=pin)]
    }
    store.cache_source("github", task, cached, "OPEN")
    store.cache_source("github", "4", {"github_file_scope": ["decisions.json"]}, "CLOSED")
    if refresh == "task_cache":
        store.add_audit_event(
            "task.dependency_satisfied",
            dict(task_id=task, dependency_task_id="4", kind="approved_merged_spec", commit=pin),
        )
        store.cache_source("github", task, {}, "OPEN")
    elif refresh == "dependency_scope":
        sync_source(
            store,
            [
                DiscoveredTask(
                    "github", "4", "spec", state="CLOSED", body="## Allowed files\n- later.md\n"
                )
            ],
        )
    elif refresh == "no_prior_edge":
        store.cache_source("github", task, {}, "OPEN")
        sync_source(
            store, [DiscoveredTask("github", task, "work", satisfied_dependencies=(("4", pin),))]
        )
        sync_source(store, [DiscoveredTask("github", task, "work")])
    else:
        sync_source(store, [DiscoveredTask("github", task, "work")])
    with pytest.raises(ApprovedDecisionError, match="decision_dependency_pin_conflict"):
        resolve(approved_repo)


def test_deleted_workload_cannot_fall_back_to_unconfigured_authority(approved_repo):
    _, revision, store, task = approved_repo
    store.add_audit_event(
        "workload_preflight.selection",
        dict(
            task_id=task,
            snapshot_digest="a" * 64,
            base_revision=revision,
            change_id="caller-schema",
            manifest_blob="b" * 40,
        ),
    )
    with pytest.raises(ApprovedDecisionError, match="selection_changed"):
        resolve(approved_repo)


@pytest.mark.parametrize("scope_change", [None, "change_id", "task_type"])
def test_configured_workload_binds_both_scope_dimensions(approved_repo, monkeypatch, scope_change):
    root, revision, store, task = approved_repo
    from stagemesh import workload_preflight as wp

    identity = dict(
        snapshot_digest="a" * 64,
        base_revision=revision,
        change_id="caller-schema",
        manifest_blob="b" * 40,
    )
    store.add_audit_event("workload_preflight.selection", dict(task_id=task, **identity))
    row = dict(change_id="caller-schema", task_type="python-api", status="READY")
    report = dict(
        configured=True,
        ok=True,
        base_revision=revision,
        snapshot_digest="a" * 64,
        manifest_blobs={"caller-schema": "b" * 40},
        admissions={task: row},
    )
    monkeypatch.setattr(wp, "preflight_workload", lambda project, source_store: report)
    changes = (
        {"change": "other"}
        if scope_change == "change_id"
        else {"task_type": "workflow"}
        if scope_change
        else {}
    )
    if scope_change:
        with pytest.raises(ApprovedDecisionError, match="decision_scope_changed"):
            resolve(approved_repo, **changes)
    else:
        assert resolve(approved_repo)["source"]["revision"] == revision


@pytest.mark.parametrize("approved_repo", [["spec.md", "decisions.data"]], indirect=True)
def test_json_record_does_not_require_filename_extension(approved_repo):
    assert resolve(approved_repo)["source"]["path"] == "decisions.data"


@pytest.mark.parametrize("approved_repo", [["decisions.json", "decisions.data"]], indirect=True)
def test_two_referenced_sources_for_same_key_are_ambiguous(approved_repo):
    with pytest.raises(ApprovedDecisionError, match="decision_ambiguous_sources"):
        resolve(approved_repo)


@pytest.mark.parametrize("approved_repo", [["spec.md"]], indirect=True)
def test_unreferenced_decision_file_is_not_authority(approved_repo):
    with pytest.raises(ApprovedDecisionError, match="decision_unanswered"):
        resolve(approved_repo)


def test_incomplete_source_refresh_cannot_resolve_an_answer(approved_repo):
    _, _, store, _ = approved_repo
    store.cache_source("github", "5", {"admission_pending": False}, "OPEN")
    with pytest.raises(ApprovedDecisionError, match="decision_source_refresh_pending"):
        resolve(approved_repo)


@pytest.fixture
def answered_planning_ledger(approved_repo, monkeypatch, request):
    from dataclasses import replace

    from test_planning_execution import _governed_config, _script

    from stagemesh import provider_planning_operations as operations
    from stagemesh import workload_preflight as wp
    from stagemesh.provider_operations import reserve_attempt
    from stagemesh.review_identity import command_snapshot
    from stagemesh.spec_planning import (
        freeze_planning_challenge,
        freeze_planning_spec,
        planning_artifact_paths,
        planning_challenge_path,
    )
    root, revision, store, task = approved_repo
    runtime = root / ".stagemesh"
    runtime.mkdir()
    (runtime / "config.json").write_text(json.dumps(_governed_config(_script(root))), encoding="utf-8")
    identity = {"snapshot_digest": "a" * 64, "base_revision": revision, "change_id": "caller-schema", "manifest_blob": "b" * 40}
    store.add_audit_event("workload_preflight.selection", dict(task_id=task, **identity))
    report = {"configured": True, "ok": True, "base_revision": revision, "snapshot_digest": "a" * 64,
                  "manifest_blobs": {"caller-schema": "b" * 40},
                  "admissions": {task: {"change_id": "caller-schema", "task_type": "python-api", "status": "READY"}}}
    monkeypatch.setattr(wp, "preflight_workload", lambda project, source_store: report)
    inputs = operations.current_planning_inputs(store, root, task, "planner")
    plan = {"behavior": ["Use approved schema"], "non_goals": [], "affected_paths": ["spec.md"],
                "acceptance_checks": ["Inspect schema"], "decisions": [], "spec_refs": ["decisions.json"],
                "baseline_sha": revision, "contract_hash": inputs.contract_digest}
    legacy = getattr(request, "param", None) == "legacy"
    if not legacy:
        planner = reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("planner", ["planner"]))
        operations.publish_planning_success(store, planner, plan)
    plan_path, _ = planning_artifact_paths(root, task)
    plan_path.parent.mkdir()
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    challenge = {"version": 2, "planning_spec_hash": freeze_planning_spec(plan).digest,
                     "planner_provider": "planner", "challenger_provider": "challenger",
                     "verdict": "needs-human-decision", "findings": [], "required_decisions": [],
                     "decision_requests": [{"key": "role.schema", "requirement_id": "REQ-5"}]}
    challenged_inputs = replace(inputs, role="CHALLENGER", plan_digest=challenge["planning_spec_hash"])
    if legacy:
        from stagemesh.domain import ExecutionKind, ExecutionStatus
        from stagemesh.planning_execution import (
            CHALLENGER_RECEIPT,
            PLANNER_RECEIPT,
            _record_receipt,
        )
        original = {key: value for key, value in challenge.items() if key != "decision_requests"}
        original.update(version=1, required_decisions=["Use which schema?"])
        for event, provider, digest in [(PLANNER_RECEIPT, "planner", challenge["planning_spec_hash"]),
                                        (CHALLENGER_RECEIPT, "challenger", freeze_planning_challenge(original).digest)]:
            execution = store.start_execution(task_id=task, claim_id=None, kind=ExecutionKind.REVIEW,
                                              actor=provider, candidate_sha=revision)
            store.finish_execution(execution, ExecutionStatus.SUCCEEDED, revision)
            _record_receipt(store, event, task, revision, inputs.contract_digest, digest,
                            {**command_snapshot(provider, [provider]), "execution_id": execution},
                            planning_spec_hash=challenge["planning_spec_hash"] if provider == "challenger" else None,
                            review_protocol_version=2 if provider == "challenger" else None)
        planning_challenge_path(root, task).write_text(json.dumps(original), encoding="utf-8")
        challenged_inputs = operations.current_planning_inputs(store, root, task, "challenger_migration")
    challenger = reserve_attempt(store, challenged_inputs, claim_id=None,
                                 command=command_snapshot("challenger", ["challenger"]))
    operations.publish_planning_success(store, challenger, challenge)
    planning_challenge_path(root, task).write_text(json.dumps(challenge), encoding="utf-8")
    yield root, store, task, plan, freeze_planning_challenge(challenge)


def test_answered_request_authorizes_revision_from_frozen_fact(answered_planning_ledger):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import reserve_attempt
    from stagemesh.review_identity import command_snapshot
    from stagemesh.spec_planning import effective_planning_decision
    root, store, task, _, challenge = answered_planning_ledger
    effective = effective_planning_decision(root, store, task, challenge,
                                           change="caller-schema", task_type="python-api")
    assert effective.verdict == "revise"
    assert operations.prepare_answered_revision(store, root, task, challenge) is not None
    inputs = operations.current_planning_inputs(store, root, task, "planner_revision")
    revised = reserve_attempt(store, inputs, claim_id=None,
                              command=command_snapshot("planner", ["planner"]))
    assert revised.attempt == 1


def _complete_answered_revision(fixture):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import reserve_attempt
    from stagemesh.review_identity import command_snapshot
    from stagemesh.spec_planning import publish_automatic_planning_revision
    root, store, task, plan, challenge = fixture
    operations.prepare_answered_revision(store, root, task, challenge)
    inputs = operations.current_planning_inputs(store, root, task, "planner_revision")
    intent = reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("planner", ["planner"]))
    revised = {**plan, "behavior": [*plan["behavior"], "Apply the verified source fact"]}
    operations.publish_planning_success(store, intent, revised)
    publish_automatic_planning_revision(store, root, task, current_spec_payload=plan,
                                       challenge_payload=json.loads(challenge.canonical_json),
                                       revised_spec_payload=revised)
    return revised


def test_answered_key_cannot_reset_allowance_after_plan_revision(answered_planning_ledger):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import OperationRefusal, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    from stagemesh.spec_planning import (
        freeze_planning_challenge,
        freeze_planning_spec,
        planning_challenge_path,
    )
    root, store, task, _, original = answered_planning_ledger
    revised = _complete_answered_revision(answered_planning_ledger)
    inputs = operations.current_planning_inputs(store, root, task, "challenger")
    intent = reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("challenger", ["challenger"]))
    repeated = {**json.loads(original.canonical_json), "planning_spec_hash": freeze_planning_spec(revised).digest}
    operations.publish_planning_success(store, intent, repeated)
    planning_challenge_path(root, task).write_text(json.dumps(repeated), encoding="utf-8")
    with pytest.raises(OperationRefusal, match="planning_decision_allowance_exhausted"):
        operations.prepare_answered_revision(store, root, task, freeze_planning_challenge(repeated))
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 4
    assert [row["reason"] for row in operations.planning_authorizations(store)] == ["ANSWERED_REVISION", "RECHALLENGE"]
    archives = list((root / ".stagemesh" / "planning" / "history").glob("*.challenge.*.json"))
    assert any(json.loads(path.read_text(encoding="utf-8")) == json.loads(original.canonical_json) for path in archives)


@pytest.mark.parametrize("kind", ["free_text", "unknown_key", "wrong_requirement", "missing_fact", "conflicting_pin"])
def test_unresolved_typed_or_free_text_request_never_authorizes_revision(answered_planning_ledger, kind):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.spec_planning import freeze_planning_challenge
    root, store, task, _, original = answered_planning_ledger
    payload = json.loads(original.canonical_json)
    if kind == "free_text":
        payload["required_decisions"] = ["A genuinely unresolved separate choice"]
    elif kind == "unknown_key":
        payload["decision_requests"].append({"key": "unknown", "requirement_id": "REQ-5"})
    elif kind == "wrong_requirement":
        payload["decision_requests"][0]["requirement_id"] = "REQ-OTHER"
    elif kind == "missing_fact":
        # An independent request without a matching approved fact keeps the whole challenge held.
        payload["decision_requests"].append({"key": "missing.fact", "requirement_id": "REQ-6"})
    else:
        store.cache_source("github", task, {"satisfied_dependencies": [
            {"task_id": "4", "kind": "approved_merged_spec", "commit": "f" * 40},
        ]}, "OPEN")
    assert operations.prepare_answered_revision(store, root, task, freeze_planning_challenge(payload)) is None
    assert operations.planning_authorizations(store) == []
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2


def test_answered_revision_publication_cut_replays_without_dispatch(answered_planning_ledger, monkeypatch):
    from stagemesh import planning_execution, spec_planning
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import reserve_attempt
    from stagemesh.review_identity import command_snapshot
    root, store, task, plan, challenge = answered_planning_ledger
    operations.prepare_answered_revision(store, root, task, challenge)
    inputs = operations.current_planning_inputs(store, root, task, "planner_revision")
    intent = reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("planner", ["planner"]))
    revised = {**plan, "behavior": [*plan["behavior"], "Apply the approved fact"]}
    operations.publish_planning_success(store, intent, revised)
    with monkeypatch.context() as interrupted:
        def cut(*args):
            raise OSError("answered artifact cut")
        interrupted.setattr(spec_planning, "_write_exclusive", cut)
        with pytest.raises(OSError, match="answered artifact cut"):
            spec_planning.publish_automatic_planning_revision(
                store, root, task, current_spec_payload=plan,
                challenge_payload=json.loads(challenge.canonical_json), revised_spec_payload=revised,
            )
    def no_dispatch(*args, **kwargs):
        raise AssertionError("durable answered revision must not redispatch")
    monkeypatch.setattr(planning_execution, "_planning_candidates", no_dispatch)
    from stagemesh.persistence import Store
    reopened = Store(store.db_path)
    try:
        planning_execution._restore_completed_revision(reopened, root, task, inputs.baseline_sha, inputs.contract_digest)
        assert spec_planning.load_planning_artifacts(root, task)[0] == revised
        assert spec_planning.load_planning_challenge(root, task) is None
        assert reopened.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 3
        assert len(operations.planning_authorizations(reopened)) == 1
    finally:
        reopened.close()


def test_answered_revision_rejects_source_pin_drift_before_publication(answered_planning_ledger):
    from stagemesh import provider_planning_operations as operations
    from stagemesh import spec_planning
    from stagemesh.provider_operations import reserve_attempt
    from stagemesh.review_identity import command_snapshot
    root, store, task, plan, challenge = answered_planning_ledger
    operations.prepare_answered_revision(store, root, task, challenge)
    inputs = operations.current_planning_inputs(store, root, task, "planner_revision")
    intent = reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("planner", ["planner"]))
    revised = {**plan, "behavior": [*plan["behavior"], "Apply approved fact"]}
    operations.publish_planning_success(store, intent, revised)
    store.cache_source("github", task, {"satisfied_dependencies": [
        {"task_id": "4", "kind": "approved_merged_spec", "commit": "f" * 40},
    ]}, "OPEN")
    with pytest.raises(spec_planning.PlanningRevisionRefusal, match="automatic revision requires"):
        spec_planning.publish_automatic_planning_revision(
            store, root, task, current_spec_payload=plan,
            challenge_payload=json.loads(challenge.canonical_json), revised_spec_payload=revised,
        )
    assert spec_planning.load_planning_artifacts(root, task)[0] == plan
    assert spec_planning.load_planning_challenge(root, task) == json.loads(challenge.canonical_json)


@pytest.mark.parametrize("mutation", ["digest", "extra", "duplicate", "fact"])
def test_answered_receipt_corruption_cannot_authorize_dispatch(answered_planning_ledger, mutation):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import OperationRefusal, _digest, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    root, store, task, _, challenge = answered_planning_ledger
    operations.prepare_answered_revision(store, root, task, challenge)
    row = next(iter(store.task_audit_events(operations.ANSWER_EVENT, task)))
    value = json.loads(row["payload"])
    if mutation == "duplicate":
        store.add_audit_event(operations.ANSWER_EVENT, value)
    else:
        if mutation == "digest":
            value["receipt_digest"] = "0" * 64
        elif mutation == "extra":
            value["approved"] = True
            value["receipt_digest"] = _digest({k: v for k, v in value.items() if k != "receipt_digest"})
        else:
            value["answers"][0]["fact"]["value"] = "unapproved substitution"
            value["receipt_digest"] = _digest({k: v for k, v in value.items() if k != "receipt_digest"})
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(value), row["id"]))
        store.conn.commit()
    inputs = operations.current_planning_inputs(store, root, task, "planner_revision")
    with pytest.raises(OperationRefusal, match="planning_answer_receipt_invalid"):
        reserve_attempt(store, inputs, claim_id=None, command=command_snapshot("planner", ["planner"]))
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2


def test_answered_revision_source_drift_refuses_prelaunch_recheck(answered_planning_ledger):
    from stagemesh import planning_execution
    from stagemesh import provider_planning_operations as operations
    root, store, task, _, challenge = answered_planning_ledger
    operations.prepare_answered_revision(store, root, task, challenge)
    store.cache_source("github", task, {"satisfied_dependencies": [
        {"task_id": "4", "kind": "approved_merged_spec", "commit": "f" * 40},
    ]}, "OPEN")
    with pytest.raises(planning_execution.PlanningExecutionError) as refused:
        planning_execution._recheck_planning_decisions(store, root, task, "planner_revision")
    assert refused.value.code == "planning_answer_not_authorized"
    assert operations.planning_authorizations(store) == []
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2



@pytest.mark.parametrize("answered_planning_ledger", ["legacy"], indirect=True)
def test_preledger_migration_allows_answered_revision_and_independent_rechallenge(answered_planning_ledger):
    from stagemesh import provider_planning_operations as operations
    from stagemesh.provider_operations import EVENT, reserve_attempt
    from stagemesh.review_identity import command_snapshot
    from stagemesh.spec_planning import freeze_planning_spec
    root, store, task, _, frozen = answered_planning_ledger
    revised = _complete_answered_revision(answered_planning_ledger)
    current = operations.current_planning_inputs(store, root, task, "challenger")
    rechallenge = reserve_attempt(store, current, claim_id=None, command=command_snapshot("challenger", ["challenger"]))
    operations.publish_planning_success(store, rechallenge, {
        **json.loads(frozen.canonical_json), "planning_spec_hash": freeze_planning_spec(revised).digest,
        "verdict": "accept", "decision_requests": [],
    })
    assert [row["reason"] for row in operations.planning_authorizations(store)] == [
        "MIGRATE_PROTOCOL3", "ANSWERED_REVISION", "RECHALLENGE"]
    assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 5
    intents = [json.loads(row["payload"]) for row in store.task_audit_events(EVENT, task)
               if json.loads(row["payload"])["event"] == "intent"]
    assert len(intents) == 3  # Historical executions remain historical, not synthesized ledger intents.
