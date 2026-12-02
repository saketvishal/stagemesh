"""Strict typed decision data; parsing alone never establishes source approval."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from .contracts import ContractError, bind_contract, bound_contract_from_record
from .git import GitError, GitWorkspace
from .persistence import Store
from .scope_manifest import literal_path
from .workload_preflight import TASK_TYPES

JsonObject = dict[str, object]
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_VALUE_TYPES = frozenset({"boolean", "integer", "string", "string_list"})


class ApprovedDecisionError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Applicability:
    change_ids: tuple[str, ...]
    task_types: tuple[str, ...]

    def matches(self, change: str, task_type: str) -> bool:
        return change in self.change_ids and task_type in self.task_types

    def payload(self) -> JsonObject:
        return {"change_ids": list(self.change_ids), "task_types": list(self.task_types)}


@dataclass(frozen=True)
class DecisionSchema:
    key: str
    requirement_id: str
    question: str
    value_type: str
    applies_to: Applicability

    def payload(self) -> JsonObject:
        return dict(
            key=self.key,
            requirement_id=self.requirement_id,
            question=self.question,
            value_type=self.value_type,
            applies_to=self.applies_to.payload(),
        )


@dataclass(frozen=True)
class DecisionFact:
    key: str
    requirement_id: str
    value: bool | int | str | tuple[str, ...]
    applies_to: Applicability

    def payload(self) -> JsonObject:
        value = list(self.value) if isinstance(self.value, tuple) else self.value
        return dict(
            key=self.key,
            requirement_id=self.requirement_id,
            value=value,
            applies_to=self.applies_to.payload(),
        )


@dataclass(frozen=True)
class DecisionDocument:
    schemas: tuple[DecisionSchema, ...]
    facts: tuple[DecisionFact, ...]

    @property
    def canonical_json(self) -> str:
        return _canonical(
            dict(
                version=1,
                schemas=[item.payload() for item in self.schemas],
                facts=[item.payload() for item in self.facts],
            )
        )


def _canonical(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _unique(pairs: list[tuple[str, object]]) -> JsonObject:
    result: JsonObject = {}
    for key, value in pairs:
        if key in result:
            raise ApprovedDecisionError("decision_duplicate_field")
        result[key] = value
    return result


def _constant(_value: str) -> object:
    raise ApprovedDecisionError("decision_invalid_json")


def _object(value: object, fields: set[str]) -> JsonObject:
    if (
        not isinstance(value, dict)
        or set(value) != fields
        or any(not isinstance(key, str) for key in value)
    ):
        raise ApprovedDecisionError("decision_invalid_fields")
    return dict(value)


def _identifier(value: object) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise ApprovedDecisionError("decision_invalid_identifier")
    return value


def _string(value: object, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > 1000 or (nonempty and not value.strip()):
        raise ApprovedDecisionError("decision_invalid_string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ApprovedDecisionError("decision_invalid_string") from exc
    return value


def _list(value: object, *, nonempty: bool = False) -> list[object]:
    if not isinstance(value, list) or len(value) > 100 or (nonempty and not value):
        raise ApprovedDecisionError("decision_invalid_list")
    return list(value)


def _strings(value: object) -> tuple[str, ...]:
    result = tuple(_string(item) for item in _list(value, nonempty=True))
    if len(set(result)) != len(result):
        raise ApprovedDecisionError("decision_duplicate_value")
    return result


def _applicability(value: object) -> Applicability:
    data = _object(value, {"change_ids", "task_types"})
    changes = tuple(_identifier(item) for item in _list(data["change_ids"], nonempty=True))
    tasks = _strings(data["task_types"])
    if len(set(changes)) != len(changes) or any(item not in TASK_TYPES for item in tasks):
        raise ApprovedDecisionError("decision_invalid_applicability")
    return Applicability(changes, tasks)


def _schema(value: object) -> DecisionSchema:
    data = _object(value, {"key", "requirement_id", "question", "value_type", "applies_to"})
    kind = data["value_type"]
    if not isinstance(kind, str) or kind not in _VALUE_TYPES:
        raise ApprovedDecisionError("decision_invalid_type")
    return DecisionSchema(
        _identifier(data["key"]),
        _identifier(data["requirement_id"]),
        _string(data["question"], nonempty=True),
        kind,
        _applicability(data["applies_to"]),
    )


def _typed_value(value: object, kind: str) -> bool | int | str | tuple[str, ...]:
    if kind == "boolean" and type(value) is bool:
        return value
    if kind == "integer" and type(value) is int:
        return value
    if kind == "string":
        return _string(value)
    if kind == "string_list":
        items = _strings(value)
        if any(not item.strip() for item in items):
            raise ApprovedDecisionError("decision_invalid_string")
        return items
    raise ApprovedDecisionError("decision_value_type_mismatch")


def _fact(value: object, schemas: dict[str, DecisionSchema]) -> DecisionFact:
    data = _object(value, {"key", "requirement_id", "value", "applies_to"})
    key, requirement = _identifier(data["key"]), _identifier(data["requirement_id"])
    schema = schemas.get(key)
    if schema is None or schema.requirement_id != requirement:
        raise ApprovedDecisionError("decision_requirement_mismatch")
    applies = _applicability(data["applies_to"])
    if not set(applies.change_ids) <= set(schema.applies_to.change_ids) or not set(
        applies.task_types
    ) <= set(schema.applies_to.task_types):
        raise ApprovedDecisionError("decision_invalid_applicability")
    return DecisionFact(key, requirement, _typed_value(data["value"], schema.value_type), applies)


def parse_decision_document(text: str) -> DecisionDocument:
    """Parse bounded data without accepting embedded/self-declared source authority."""
    try:
        data = _object(
            json.loads(text, object_pairs_hook=_unique, parse_constant=_constant),
            {"version", "schemas", "facts"},
        )
        if type(data["version"]) is not int or data["version"] != 1:
            raise ApprovedDecisionError("decision_version_unsupported")
        if len(_canonical(data)) > 64000:
            raise ApprovedDecisionError("decision_document_over_budget")
        schemas = tuple(_schema(item) for item in _list(data["schemas"]))
        by_key = {item.key: item for item in schemas}
        facts = tuple(_fact(item, by_key) for item in _list(data["facts"]))
        if len(by_key) != len(schemas) or len({item.key for item in facts}) != len(facts):
            raise ApprovedDecisionError("decision_duplicate_key")
        return DecisionDocument(schemas, facts)
    except ApprovedDecisionError:
        raise
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        raise ApprovedDecisionError("decision_invalid_json") from exc


def match_decision(
    document: DecisionDocument, key: str, requirement: str, change: str, task_type: str
) -> tuple[DecisionSchema, DecisionFact]:
    """Match a typed request exactly; caller must establish frozen source authority."""
    schemas = [
        item
        for item in document.schemas
        if item.key == key
        and item.requirement_id == requirement
        and item.applies_to.matches(change, task_type)
    ]
    facts = [
        item
        for item in document.facts
        if item.key == key
        and item.requirement_id == requirement
        and item.applies_to.matches(change, task_type)
    ]
    if len(schemas) != 1 or len(facts) != 1:
        raise ApprovedDecisionError("decision_unanswered")
    return schemas[0], facts[0]


@dataclass(frozen=True)
class DecisionSource:
    path: str
    revision: str
    blob_sha: str
    document: DecisionDocument

    def binding(self) -> JsonObject:
        return dict(path=self.path, revision=self.revision, blob_sha=self.blob_sha)

    def resolve(self, key: str, requirement: str, change: str, task_type: str) -> JsonObject:
        schema, fact = match_decision(self.document, key, requirement, change, task_type)
        payload = dict(schema=schema.payload(), fact=fact.payload(), source=self.binding())
        return dict(
            **payload, fact_digest=hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
        )


def read_decision_source(project: Path, path: str, revision: str) -> DecisionSource:
    """Read literal immutable Git data; caller must prove the path/revision are approved."""
    blob, source = _read_source_blob(project, path, revision)
    return DecisionSource(path, revision, blob, parse_decision_document(source))


def _read_source_blob(project: Path, path: str, revision: str) -> tuple[str, str]:
    if not literal_path(path) or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision) is None:
        raise ApprovedDecisionError("decision_source_identity_invalid")
    git = GitWorkspace(project)
    try:
        resolved = git.run(
            "--no-replace-objects", "rev-parse", "--verify", f"{revision}^{{commit}}"
        ).stdout.strip()
        if resolved != revision:
            raise ApprovedDecisionError("decision_source_revision_changed")
        entry = git.run(
            "--no-replace-objects", "ls-tree", "-z", revision, "--", f":(literal){path}"
        ).stdout
        metadata, separator, actual_path = entry.rstrip("\x00").partition("\t")
        fields = metadata.split()
        if (
            not separator
            or actual_path != path
            or len(fields) != 3
            or fields[0] not in {"100644", "100755"}
            or fields[1] != "blob"
        ):
            raise ApprovedDecisionError("decision_source_not_regular_blob")
        blob = fields[2]
        size = int(git.run("--no-replace-objects", "cat-file", "-s", blob).stdout.strip())
        # Bound physical input before parsing; canonical data has the stricter character budget.
        if size > 1_000_000:
            raise ApprovedDecisionError("decision_source_over_budget")
        source = git.run("--no-replace-objects", "cat-file", "blob", blob, encoding="utf-8").stdout
        return blob, source
    except ApprovedDecisionError:
        raise
    except (GitError, OSError, UnicodeError, ValueError) as exc:
        raise ApprovedDecisionError("decision_source_unreadable") from exc


def _approved_inputs(project: Path, store: Store, task: str) -> tuple[tuple[str, ...], str]:
    record, baseline = store.task_contract(task), store.task_baseline(task)
    if record is None or baseline is None:
        raise ApprovedDecisionError("decision_contract_missing")
    try:
        bound = bound_contract_from_record(dict(record))
        current = bind_contract(project, task, baseline_sha=baseline)
    except (ContractError, ValueError, OSError) as exc:
        raise ApprovedDecisionError("decision_contract_invalid") from exc
    if (
        not bound.contract.explicit
        or bound.baseline_sha != baseline
        or current.digest != bound.digest
    ):
        raise ApprovedDecisionError("decision_contract_changed")
    return tuple(bound.contract.spec_refs), str(baseline)


def _source_revision(
    project: Path, store: Store, task: str, baseline: str, change: str, task_type: str
) -> str:
    from .workload_preflight import (
        frozen_workload_selection_problem,
        preflight_workload,
        workload_identity,
    )

    report = preflight_workload(project, store)
    problem = frozen_workload_selection_problem(project, store, task, report=report)
    if problem is not None:
        raise ApprovedDecisionError(problem)
    if not report.get("configured"):
        return baseline
    identity = workload_identity(report, task)
    admissions = report.get("admissions")
    row = admissions.get(task) if isinstance(admissions, dict) else None
    if identity is None or not isinstance(row, dict) or row.get("status") != "READY":
        raise ApprovedDecisionError("decision_workload_missing")
    if identity["change_id"] != change or row.get("task_type") != task_type:
        raise ApprovedDecisionError("decision_scope_changed")
    return str(identity["base_revision"])


def _retained_dependencies(store: Store, task: str) -> list[JsonObject]:
    dependencies: list[JsonObject] = []
    for row in store.task_audit_events("task.dependency_satisfied", task):
        try:
            data = _object(
                json.loads(row["payload"], object_pairs_hook=_unique),
                {"task_id", "dependency_task_id", "kind", "commit"},
            )
        except (ValueError, TypeError) as exc:
            raise ApprovedDecisionError("decision_dependency_invalid") from exc
        dependencies.append(
            dict(task_id=data["dependency_task_id"], kind=data["kind"], commit=data["commit"])
        )
    return dependencies


def _dependency_pins(store: Store, task: str, revision: str) -> None:
    row = store.get_task(task)
    if row is None:
        raise ApprovedDecisionError("decision_task_missing")
    state = store.source_state(str(row["source"]), str(row["source_id"]))
    if "admission_pending" in state:
        raise ApprovedDecisionError("decision_source_refresh_pending")
    dependencies = state.get("satisfied_dependencies", [])
    if not isinstance(dependencies, list):
        raise ApprovedDecisionError("decision_dependency_invalid")
    for dependency in [*dependencies, *_retained_dependencies(store, task)]:
        if (
            not isinstance(dependency, dict)
            or set(dependency) != {"task_id", "kind", "commit"}
            or dependency["kind"] != "approved_merged_spec"
            or not isinstance(dependency["task_id"], str)
            or not dependency["task_id"]
            or not isinstance(dependency["commit"], str)
            or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", dependency["commit"]) is None
        ):
            raise ApprovedDecisionError("decision_dependency_invalid")
        spec = store.source_state(str(row["source"]), str(dependency["task_id"]))
        if "admission_pending" in spec:
            raise ApprovedDecisionError("decision_source_refresh_pending")
        # Old receipts have no immutable path scope. Mutable cached issue text
        # cannot establish that a retained pin is unrelated to this decision.
        if dependency["commit"] != revision:
            raise ApprovedDecisionError("decision_dependency_pin_conflict")


def resolve_approved_decision(
    project: Path,
    store: Store,
    task: str,
    key: str,
    requirement: str,
    *,
    change: str,
    task_type: str,
) -> JsonObject:
    """Resolve only contract-listed JSON at frozen authority, never provider provenance.

    The runtime supplies its task scope. Configured workloads additionally bind that
    scope to the frozen admission record; unconfigured tasks use their bound baseline.
    """
    _identifier(key)
    _identifier(requirement)
    _identifier(change)
    if task_type not in TASK_TYPES:
        raise ApprovedDecisionError("decision_invalid_applicability")
    refs, baseline = _approved_inputs(project, store, task)
    revision = _source_revision(project, store, task, baseline, change, task_type)
    sources = []
    _dependency_pins(store, task, revision)
    for path in refs:
        blob, text = _read_source_blob(project, path, revision)
        if not path.lower().endswith(".json") and not text.lstrip().startswith(("{", "[")):
            continue
        source = DecisionSource(path, revision, blob, parse_decision_document(text))
        if any(schema.key == key for schema in source.document.schemas):
            sources.append(source)
    if not sources:
        raise ApprovedDecisionError("decision_unanswered")
    if len(sources) != 1:
        raise ApprovedDecisionError("decision_ambiguous_sources")
    return sources[0].resolve(key, requirement, change, task_type)
