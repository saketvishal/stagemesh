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
