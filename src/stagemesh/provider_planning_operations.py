"""Exact durable planning results, joined to their pre-launch operation intent."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path

from .domain import ExecutionStatus
from .persistence import Store
from .provider_operations import (
    EVENT as OP_EVENT,
    DispatchIntent,
    JsonObject,
    OperationInputs,
    OperationRefusal,
    _digest,
    _history,
    _input,
    _intent,
    _raw_inputs,
    _unique,
    finish_attempt,
)
from .spec_planning import freeze_planning_challenge, freeze_planning_spec

RESULT_EVENT = "provider.planning_result"
AUTH_EVENT = "provider.planning_authorized"


ANSWER_EVENT = "planning.approved_answers"


def _answer_authority(inputs: OperationInputs) -> str:
    return _digest({
        "task_id": inputs.task_id, "repository": inputs.repository,
        "baseline_sha": inputs.baseline_sha, "contract_digest": inputs.contract_digest,
        "workload_digest": inputs.workload_digest,
    })


def _answer_receipts(store: Store, task: str) -> list[JsonObject]:
    from .approved_decisions import match_decision, parse_decision_document
    from .provider_operations import _hex
    from .scope_manifest import literal_path
    receipts = []
    seen = set()
    for row in store.task_audit_events(ANSWER_EVENT, task):
        try:
            value = json.loads(row["payload"], object_pairs_hook=_unique)
            if not isinstance(value, dict) or set(value) != {
                "version", "task_id", "inputs", "challenger_intent", "original_execution",
                "scope", "answers", "receipt_digest",
            } or type(value["version"]) is not int or value["version"] != 1:
                raise ValueError("fields")
            if value["receipt_digest"] != _digest({k: v for k, v in value.items() if k != "receipt_digest"}):
                raise ValueError("digest")
            inputs = _input(value["inputs"])
            scope = value["scope"]
            answers = value["answers"]
            if (inputs.task_id != task or value["task_id"] != task
                    or not isinstance(scope, dict)
                    or set(scope) != {"change_id", "task_type", "workload_selection"}
                    or not isinstance(scope["workload_selection"], dict)
                    or _digest({"task_id": task, **scope["workload_selection"]}) != inputs.workload_digest
                    or scope["change_id"] != scope["workload_selection"].get("change_id")
                    or not isinstance(answers, list) or not 1 <= len(answers) <= 100
                    or value["receipt_digest"] in seen):
                raise ValueError("binding")
            keys = set()
            for answer in answers:
                if not isinstance(answer, dict) or set(answer) != {"fact", "schema", "source", "fact_digest"}:
                    raise ValueError("answer")
                source = answer["source"]
                if (not isinstance(source, dict) or set(source) != {"path", "revision", "blob_sha"}
                        or not literal_path(source["path"]) or not _hex(source["blob_sha"], (40, 64))
                        or source["revision"] != scope["workload_selection"].get("base_revision")
                        or answer["fact_digest"] != _digest({k: answer[k] for k in ("fact", "schema", "source")})):
                    raise ValueError("source")
                document = parse_decision_document(json.dumps({
                    "version": 1, "schemas": [answer["schema"]], "facts": [answer["fact"]],
                }))
                schema = document.schemas[0]
                match_decision(document, schema.key, schema.requirement_id, scope["change_id"], scope["task_type"])
                if schema.key in keys:
                    raise ValueError("duplicate answer")
                keys.add(schema.key)
            seen.add(value["receipt_digest"])
            receipts.append(value)
        except (ValueError, TypeError, KeyError, OverflowError, IndexError) as exc:
            raise OperationRefusal("planning_answer_receipt_invalid") from exc
    return receipts


def prepare_answered_revision(store: Store, project: Path, task: str, frozen) -> JsonObject | None:
    """Freeze resolved facts as evidence; reservation separately consumes the decision-key allowance."""
    from .spec_planning import effective_planning_decision
    from .workload_preflight import preflight_workload, workload_identity

    challenge = frozen.challenge
    if frozen.version != 2 or not challenge.decision_requests or challenge.required_decisions:
        return None
    current = current_planning_inputs(store, project, task, "planner_revision")
    if current is None:
        return None
    report = preflight_workload(project, store)
    identity = workload_identity(report, task) if report.get("configured") else None
    row = report.get("admissions", {}).get(task)
    if identity is None or not isinstance(row, dict) or row.get("status") != "READY":
        return None  # no authoritative applicability; never infer scope from a fact
    effective = effective_planning_decision(
        project, store, task, frozen, change=identity["change_id"], task_type=row["task_type"],
    )
    if effective.verdict != "revise" or effective.unresolved_requests:
        return None
    history = _history(store)
    challenger = _latest_role(history, task, "CHALLENGER")
    prior = _prior_result(store, challenger, history)
    if (prior.artifact_digest != frozen.digest or current.challenge_digest != frozen.digest
            or not _same_authority(prior.inputs, current)):
        raise OperationRefusal("planning_answer_authority_changed")
    value = {
        "version": 1, "task_id": task, "inputs": _raw_inputs(current),
        "challenger_intent": challenger["digest"], "original_execution": prior.execution_id,
        "scope": {"change_id": identity["change_id"], "task_type": row["task_type"],
                  "workload_selection": identity},
        "answers": list(effective.approved_answers),
    }
    value["receipt_digest"] = _digest(value)
    existing = [item for item in _answer_receipts(store, task) if item["inputs"] == value["inputs"]]
    if existing and existing != [value]:
        raise OperationRefusal("planning_answer_receipt_conflict")
    if not existing:
        store.add_audit_event(ANSWER_EVENT, value)
    _answered_revision_proof(store, current, challenger, prior)
    return value


def _answered_revision_proof(
    store: Store, current: OperationInputs, challenger: JsonObject, result: PlanningResult,
) -> JsonObject:
    challenge = freeze_planning_challenge(result.payload).challenge
    receipts = _answer_receipts(store, current.task_id)
    matches = [row for row in receipts if row["inputs"] == _raw_inputs(current)]
    if len(matches) != 1 or challenge.version != 2 or challenge.required_decisions or not challenge.decision_requests:
        raise OperationRefusal("planning_answer_not_authorized")
    receipt = matches[0]
    requests = {(item.key, item.requirement_id) for item in challenge.decision_requests}
    answers = {(item["schema"]["key"], item["schema"]["requirement_id"]) for item in receipt["answers"]}
    if (requests != answers or receipt["challenger_intent"] != challenger["digest"]
            or receipt["original_execution"] != result.execution_id):
        raise OperationRefusal("planning_answer_not_authorized")
    keys = sorted(key for key, _ in requests)
    authority = _answer_authority(current)
    for item in planning_authorizations(store):
        if item["reason"] != "ANSWERED_REVISION":
            continue
        proof = item["proof"]
        if not isinstance(proof, dict):
            raise OperationRefusal("planning_authorization_invalid")
        if (proof.get("answer_authority") == authority
                and set(proof.get("decision_keys", [])) & set(keys)
                and item["new_inputs_digest"] != _digest(_raw_inputs(current))):
            raise OperationRefusal("planning_decision_allowance_exhausted")
    return {"answer_receipt": receipt["receipt_digest"], "answer_authority": authority,
            "decision_keys": keys}


def answered_revision_result_matches(store: Store, project: Path, task: str, plan: str, challenge: str, revised: str) -> bool:
    """Publication may use typed authority only after that exact authorized planner succeeded."""
    try:
        history = _history(store)
        intent = _latest_role(history, task, "PLANNER")
        inputs = _input(intent["inputs"])
        result = _prior_result(store, intent, history)
        matched = (
            inputs.plan_digest == plan and inputs.challenge_digest == challenge
            and result.artifact_digest == revised
            and any(row["reason"] == "ANSWERED_REVISION"
                    and row["receipt_digest"] == inputs.authorization_digest
                    for row in planning_authorizations(store))
        )
        if not matched:
            return False
        original = _prior_result(store, _latest_role(history, task, "CHALLENGER"), history)
        return prepare_answered_revision(store, project, task, freeze_planning_challenge(original.payload)) is not None
    except OperationRefusal:
        return False


LEGACY_EVENT = "planning.legacy_migration_proof"


def _legacy_receipt(store, current, event, artifact, plan_hash):
    from .review_identity import valid_command_snapshot
    matches = []
    for row in store.task_audit_events(event, current.task_id):
        data = json.loads(row["payload"], object_pairs_hook=_unique)
        if data.get("artifact_digest") == artifact:
            matches.append((row, data))
    if len(matches) != 1:
        raise OperationRefusal("planning_legacy_receipt_unproven")
    row, data = matches[0]
    fields = {"task_id", "baseline_sha", "contract_digest", "artifact_digest", "planning_spec_hash",
              "provider", "command_digest", "alias_digests", "execution_id", "provider_invoked",
              "review_protocol_version"}
    if (set(data) != fields or not valid_command_snapshot(data)
            or len(set(data["alias_digests"])) != len(data["alias_digests"])
            or data["task_id"] != current.task_id or data["baseline_sha"] != current.baseline_sha
            or data["contract_digest"] != current.contract_digest or data["provider_invoked"] is not True
            or data["planning_spec_hash"] != plan_hash or not isinstance(data["execution_id"], str)
            or (event == "planning.challenge_produced" and
                (type(data["review_protocol_version"]) is not int or data["review_protocol_version"] != 2))
            or (event == "planning.spec_produced" and data["review_protocol_version"] is not None)):
        raise OperationRefusal("planning_legacy_receipt_unproven")
    execution = store.conn.execute("SELECT * FROM executions WHERE id=?", (data["execution_id"],)).fetchone()
    if (execution is None or execution["task_id"] != current.task_id or execution["kind"] != "REVIEW"
            or execution["status"] != "SUCCEEDED" or execution["actor"] != data["provider"]
            or execution["candidate_sha"] != current.baseline_sha
            or str(execution["result"]).startswith("planning_result:")
            or not execution["started_at"] <= execution["updated_at"] <= row["created_at"]):
        raise OperationRefusal("planning_legacy_execution_unproven")
    # A real ledger-owned execution must never be reclassified as historical evidence.
    linked = 0
    for recorded in store.conn.execute("SELECT payload FROM audit_events WHERE event_type IN (?,?,?)",
                                       ("provider.operation", "planning.spec_produced", "planning.challenge_produced")):
        other = json.loads(recorded["payload"], object_pairs_hook=_unique)
        if other.get("execution_id") == data["execution_id"]:
            linked += 1
            if other != data:
                raise OperationRefusal("planning_legacy_execution_conflict")
    if linked != 1:
        raise OperationRefusal("planning_legacy_execution_conflict")
    return {"event_id": row["id"], "receipt": data, "execution": dict(execution)}


def _legacy_workload_selections(
    store: Store, current: OperationInputs, planner_receipt_id: str, planner_started_at: float,
    retained: list[JsonObject] | None,
) -> list[JsonObject]:
    """Check all observations and keep the original pre-execution receipt identities."""
    rows = store.conn.execute(
        "SELECT selection.id, selection.payload, selection.created_at, "
        "selection.rowid < planner.rowid AS before_planner "
        "FROM audit_events AS selection JOIN audit_events AS planner ON planner.id=? "
        "WHERE selection.event_type='workload_preflight.selection' "
        "AND json_extract(CASE WHEN json_valid(selection.payload) THEN selection.payload ELSE '{}' END, '$.task_id')=? "
        "ORDER BY selection.created_at, selection.rowid",
        (planner_receipt_id, current.task_id),
    )
    evidence = {}
    for row in rows:
        data = json.loads(row["payload"], object_pairs_hook=_unique)
        if _digest(data) != current.workload_digest:
            raise OperationRefusal("planning_legacy_workload_unproven")
        if row["before_planner"] and row["created_at"] <= planner_started_at:
            evidence[row["id"]] = {"event_id": row["id"], "payload": data}
    if current.workload_digest is not None and not evidence:
        raise OperationRefusal("planning_legacy_workload_unproven")
    if retained is None:
        return list(evidence.values())
    ids = {row["event_id"] for row in retained}
    verified = [value for key, value in evidence.items() if key in ids]
    if (current.workload_digest is not None and not verified) or verified != retained:
        raise OperationRefusal("planning_legacy_workload_unproven")
    return verified


def _legacy_value(store, current, plan, challenge, *, retained_selections=None):
    frozen_plan, frozen_challenge = freeze_planning_spec(plan), freeze_planning_challenge(challenge)
    if (current.role != "CHALLENGER" or current.approval_digest is not None
            or current.candidate_sha != current.baseline_sha
            or frozen_plan.digest != current.plan_digest or frozen_challenge.digest != current.challenge_digest
            or frozen_plan.spec.baseline_sha != current.baseline_sha
            or frozen_plan.spec.contract_hash != current.contract_digest or frozen_challenge.version != 1
            or frozen_challenge.challenge.planning_spec_hash != current.plan_digest):
        raise OperationRefusal("planning_legacy_authority_changed")
    planner = _legacy_receipt(store, current, "planning.spec_produced", current.plan_digest, None)
    challenger = _legacy_receipt(store, current, "planning.challenge_produced", current.challenge_digest, current.plan_digest)
    left, right = planner["receipt"], challenger["receipt"]
    if (left["provider"] != frozen_challenge.challenge.planner_provider
            or right["provider"] != frozen_challenge.challenge.challenger_provider
            or left["provider"] == right["provider"]
            or set(left["alias_digests"]) & set(right["alias_digests"])
            or planner["execution"]["updated_at"] > challenger["execution"]["started_at"]):
        raise OperationRefusal("planning_roles_not_independent")
    selections = _legacy_workload_selections(
        store, current, planner["event_id"], planner["execution"]["started_at"], retained_selections,
    )
    value = {"version": 1, "task_id": current.task_id, "inputs": _raw_inputs(current),
             "plan": {k: v for k, v in json.loads(frozen_plan.canonical_json).items() if k != "version"},
             "challenge": json.loads(frozen_challenge.canonical_json),
             "planner": planner, "challenger": challenger, "selections": selections}
    value["receipt_digest"] = _digest(value)
    return value


def _legacy_imports(store, task):
    values = []
    for row in store.task_audit_events(LEGACY_EVENT, task):
        try:
            value = json.loads(row["payload"], object_pairs_hook=_unique)
            if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
                raise ValueError("legacy version")
            current = _input(value["inputs"])
            if value != _legacy_value(
                store, current, value["plan"], value["challenge"], retained_selections=value["selections"],
            ):
                raise ValueError("legacy evidence changed")
            if current.task_id != task or any(_same_authority(_input(v["inputs"]), current) for v in values):
                raise ValueError("duplicate authority")
            values.append(value)
        except (TypeError, ValueError, KeyError, AttributeError, OverflowError) as exc:
            raise OperationRefusal("planning_legacy_proof_invalid") from exc
    return values


def prepare_legacy_migration(store, current, plan, challenge):
    """Retain genuine historical evidence, never synthesize a historical operation intent."""
    with store.conn.atomic():
        old = [item for item in _legacy_imports(store, current.task_id)
               if _same_authority(_input(item["inputs"]), current)]
        try:
            value = _legacy_value(
                store, current, plan, challenge, retained_selections=old[0]["selections"] if old else None,
            )
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise OperationRefusal("planning_legacy_proof_invalid") from exc
        history = _history(store)
        if old:
            if old != [value]:
                raise OperationRefusal("planning_migration_exhausted")
            return old[0]
        if any(row["event"] == "intent" and row["task_id"] == current.task_id
               and _input(row["inputs"]).role in {"PLANNER", "CHALLENGER"} for row in history):
            raise OperationRefusal("planning_legacy_predecessor_conflict")
        if store.conn.execute("SELECT 1 FROM executions WHERE task_id=? AND status IN ('RUNNING','UNKNOWN')",
                              (current.task_id,)).fetchone():
            raise OperationRefusal("legacy_operation_unknown")
        store.add_audit_event(LEGACY_EVENT, value)
        return value


def _legacy_for_inputs(store, current):
    matches = [value for value in _legacy_imports(store, current.task_id)
               if _same_authority(_input(value["inputs"]), current)]
    if len(matches) != 1:
        raise OperationRefusal("planning_legacy_proof_missing")
    return matches[0]


def _legacy_planner(value, current):
    receipt = value["planner"]["receipt"]
    command = {key: receipt[key] for key in ("provider", "command_digest", "alias_digests")}
    inputs = replace(current, role="PLANNER", plan_digest=None, challenge_digest=None, authorization_digest=None)
    return PlanningResult(value["plan"], value["inputs"]["plan_digest"], command, receipt["execution_id"], inputs)


def _initial_transition_payload(store, current, history):
    value = _legacy_for_inputs(store, current)
    original = _input(value["inputs"])
    if current.role == "CHALLENGER":
        if _raw_inputs(current) != _raw_inputs(original):
            raise OperationRefusal("planning_migration_exhausted")
        reason, proof = "MIGRATE_PROTOCOL3", {"authority_digest": _answer_authority(current)}
    elif current.role == "PLANNER":
        reason, proof = _planner_revision_proof(store, current, None, _legacy_planner(value, current), history)
    else:
        raise OperationRefusal("planning_legacy_role_invalid")
    payload = {"version": 1, "reason": reason, "task_id": current.task_id, "role": current.role,
               "predecessor_operation": None, "old_inputs_digest": None,
               "new_inputs_digest": _digest(_raw_inputs(current)),
               "proof": {**proof, "legacy_proof": value["receipt_digest"]}}
    payload["receipt_digest"] = _digest(payload)
    return payload


def authorize_initial_planning(store, current, history):
    if current.plan_digest is None or (current.role == "CHALLENGER" and current.challenge_digest is None):
        return current
    if store.conn.execute("SELECT 1 FROM executions WHERE task_id=? AND status IN ('RUNNING','UNKNOWN')",
                          (current.task_id,)).fetchone():
        raise OperationRefusal("legacy_operation_unknown")
    payload = _initial_transition_payload(store, current, history)
    existing = [row for row in planning_authorizations(store) if row["new_inputs_digest"] == payload["new_inputs_digest"]]
    if existing and existing != [payload]:
        raise OperationRefusal("planning_authorization_conflict")
    if not existing:
        store.add_audit_event(AUTH_EVENT, payload)
    return replace(current, authorization_digest=payload["receipt_digest"])

_FIELDS = {
    "version",
    "task_id",
    "intent_digest",
    "operation_digest",
    "execution_id",
    "artifact_kind",
    "artifact_digest",
    "payload",
    "result_digest",
}


@dataclass(frozen=True)
class PlanningResult:
    payload: JsonObject
    artifact_digest: str
    command: JsonObject
    execution_id: str
    inputs: OperationInputs


def current_planning_inputs(
    store: Store, project: Path, task: str, purpose: str
) -> OperationInputs | None:
    """Re-read protected authority and exact artifacts before reservation or replay."""
    from .config import load_config
    from .contracts import bind_contract, bound_contract_from_record
    from .exact_delivery import required
    from .workload_preflight import (
        frozen_workload_selection_problem,
        preflight_workload,
        workload_identity,
    )

    if purpose not in {"planner", "planner_revision", "challenger", "challenger_migration"}:
        raise OperationRefusal("planning_operation_role_invalid")
    config = load_config(project)
    history = _history(store)
    if (
        config.governance_profile != "governed-sdd"
        and not required(store, task, project)
        and not any(row["task_id"] == task for row in history)
    ):
        return None
    report = preflight_workload(project, store)
    if problem := frozen_workload_selection_problem(project, store, task, report=report):
        raise OperationRefusal(problem)
    workload = workload_identity(report, task) if report.get("configured") else None
    if report.get("configured") and workload is None:
        raise OperationRefusal("operation_workload_missing")
    record, baseline = store.task_contract(task), store.task_baseline(task)
    if record is None or baseline is None:
        raise OperationRefusal("operation_contract_missing")
    bound = bound_contract_from_record(dict(record))
    if (
        bound.baseline_sha != baseline
        or bind_contract(project, task, baseline_sha=baseline).digest != bound.digest
    ):
        raise OperationRefusal("operation_contract_changed")
    if not config.github.owner or not config.github.repo:
        raise OperationRefusal("operation_repository_missing")
    plan, challenge = _planning_artifacts(project, task, purpose, str(baseline), str(bound.digest))
    result = OperationInputs(
        task,
        f"{config.github.owner}/{config.github.repo}".casefold(),
        str(baseline),
        str(bound.digest),
        None if workload is None else _digest({"task_id": task, **workload}),
        "CHALLENGER" if purpose in {"challenger", "challenger_migration"} else "PLANNER",
        str(baseline),
        plan,
        challenge,
        None,
    )
    result.validate()
    if purpose == "challenger_migration":
        originals = [row for row in history if row["event"] == "intent"
                     and _input(row["inputs"]).scope == result.scope
                     and _input(row["inputs"]).challenge_digest is None
                     and _input(row["inputs"]).plan_digest == result.plan_digest]
        if not originals:
            from .spec_planning import load_planning_artifacts, load_planning_challenge
            prepare_legacy_migration(store, result, load_planning_artifacts(project, task)[0],
                                     load_planning_challenge(project, task))
            return result
        prior = _prior_result(store, originals[-1], history)
        if (not _same_authority(prior.inputs, result)
                or prior.artifact_digest != result.challenge_digest
                or freeze_planning_challenge(prior.payload).version != 1):
            raise OperationRefusal("planning_migration_predecessor_unproven")
    return result


def _planning_artifacts(
    project: Path, task: str, purpose: str, baseline: str, contract: str
) -> tuple[str | None, str | None]:
    from .spec_planning import load_planning_artifacts, load_planning_challenge

    if purpose == "planner":
        return None, None
    payload, approval = load_planning_artifacts(project, task)
    plan = freeze_planning_spec(payload)
    if (plan.spec.baseline_sha, plan.spec.contract_hash) != (baseline, contract):
        raise OperationRefusal("planning_operation_artifact_changed")
    if purpose == "challenger":
        return plan.digest, None
    challenge = freeze_planning_challenge(load_planning_challenge(project, task))
    if approval is not None or challenge.challenge.planning_spec_hash != plan.digest:
        raise OperationRefusal("planning_operation_revision_unproven")
    if purpose == "challenger_migration" and challenge.version != 1:
        raise OperationRefusal("planning_migration_not_authorized")
    return plan.digest, challenge.digest


def _artifact(inputs: OperationInputs, command: JsonObject, payload: JsonObject) -> tuple[str, str]:
    if inputs.candidate_sha != inputs.baseline_sha:
        raise OperationRefusal("planning_result_authority_changed")
    if inputs.role == "PLANNER":
        plan = freeze_planning_spec(payload)
        if (plan.spec.contract_hash, plan.spec.baseline_sha) != (
            inputs.contract_digest,
            inputs.baseline_sha,
        ):
            raise OperationRefusal("planning_result_authority_changed")
        return "plan", plan.digest
    if inputs.role == "CHALLENGER":
        frozen = freeze_planning_challenge(payload)
        challenge = frozen.challenge
        if (
            challenge.planning_spec_hash != inputs.plan_digest
            or challenge.challenger_provider != command["provider"]
            or (inputs.challenge_digest is not None and frozen.version != 2)
        ):
            raise OperationRefusal("planning_result_authority_changed")
        return "challenge", frozen.digest
    raise OperationRefusal("planning_result_role_invalid")


_OPTIONAL_RESULT_FIELDS = {"requested_model", "verified_effective_model"}


def publish_planning_success(
    store: Store,
    receipt: DispatchIntent,
    payload: JsonObject,
    *,
    requested_model: str | None = None,
    verified_effective_model: str | None = None,
) -> None:
    """After confirmed cleanup, publish accepted output and terminal receipt atomically."""
    history = _history(store)
    intent = _intent(history, receipt)
    inputs = _input(intent["inputs"])
    command = intent["command"]
    if not isinstance(command, dict):
        raise OperationRefusal("planning_result_command_invalid")
    kind, digest = _artifact(inputs, command, payload)
    value: JsonObject = dict(
        version=1,
        task_id=inputs.task_id,
        intent_digest=receipt.intent_digest,
        operation_digest=receipt.operation_digest,
        execution_id=receipt.execution_id,
        artifact_kind=kind,
        artifact_digest=digest,
        payload=payload,
    )
    if isinstance(requested_model, str) and requested_model.strip():
        value["requested_model"] = requested_model
    if isinstance(verified_effective_model, str) and verified_effective_model.strip():
        value["verified_effective_model"] = verified_effective_model
    value["result_digest"] = _digest(value)
    finish_attempt(
        store,
        receipt,
        ExecutionStatus.SUCCEEDED,
        candidate_sha=inputs.candidate_sha,
        result=f"planning_result:{value['result_digest']}",
        publish=lambda: store.add_audit_event(RESULT_EVENT, value),
    )


def _result_rows(store: Store, task: str) -> list[JsonObject]:
    values: list[JsonObject] = []
    seen: set[str] = set()
    for row in store.task_audit_events(RESULT_EVENT, task):
        try:
            value = json.loads(row["payload"], object_pairs_hook=_unique)
            if (
                not isinstance(value, dict)
                or not _FIELDS <= set(value)
                or not set(value) <= (_FIELDS | _OPTIONAL_RESULT_FIELDS)
                or type(value["version"]) is not int
                or value["version"] != 1
            ):
                raise ValueError("fields")
            for opt_key in _OPTIONAL_RESULT_FIELDS:
                if opt_key in value and (not isinstance(value[opt_key], str) or not value[opt_key].strip()):
                    raise ValueError("optional_model_field")
            if value["result_digest"] != _digest(
                {key: item for key, item in value.items() if key != "result_digest"}
            ):
                raise ValueError("digest")
            intent_digest = value["intent_digest"]
            if not isinstance(intent_digest, str) or intent_digest in seen:
                raise ValueError("duplicate result")
            seen.add(intent_digest)
            values.append(value)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise OperationRefusal("planning_result_invalid") from exc
    return values


def _verified_result(value: JsonObject, intent: JsonObject, terminal: JsonObject) -> PlanningResult:
    inputs = _input(intent["inputs"])
    command, payload = intent["command"], value["payload"]
    if not isinstance(command, dict) or not isinstance(payload, dict):
        raise OperationRefusal("planning_result_invalid")
    if (
        value["task_id"],
        value["intent_digest"],
        value["operation_digest"],
        value["execution_id"],
    ) != (inputs.task_id, intent["digest"], intent["operation_digest"], intent["execution_id"]):
        raise OperationRefusal("planning_result_identity_changed")
    kind, digest = _artifact(inputs, command, payload)
    if (value["artifact_kind"], value["artifact_digest"]) != (kind, digest):
        raise OperationRefusal("planning_result_artifact_changed")
    if (
        terminal["status"] != ExecutionStatus.SUCCEEDED
        or terminal["candidate_sha"] != inputs.candidate_sha
        or terminal["result"] != f"planning_result:{value['result_digest']}"
    ):
        raise OperationRefusal("planning_result_terminal_unproven")
    enriched_command = dict(command)
    for opt_key in _OPTIONAL_RESULT_FIELDS:
        if opt_key in value:
            enriched_command[opt_key] = value[opt_key]
    return PlanningResult(dict(payload), digest, enriched_command, str(intent["execution_id"]), inputs)


def completed_planning_result(store: Store, inputs: OperationInputs) -> PlanningResult | None:
    """Return one exact successful result; unknown or incomplete success remains held."""
    inputs.validate()
    history = _history(store)
    values = _result_rows(store, inputs.task_id)
    intents = [
        row
        for row in history
        if row["event"] == "intent" and _input(row["inputs"]).scope == inputs.scope
    ]
    if not intents:
        if values:
            # Results of another role are fine only if joined by validation below.
            _validate_all_results(values, history)
        return None
    _validate_all_results(values, history)
    latest = intents[-1]
    if _raw_inputs(_input(latest["inputs"])) != _raw_inputs(inputs):
        return None  # changed inputs still need explicit authorization before reserve
    terminals = [
        row
        for row in history
        if row["event"] == "terminal" and row["intent_digest"] == latest["digest"]
    ]
    if not terminals or terminals[0]["status"] == ExecutionStatus.UNKNOWN:
        raise OperationRefusal("operation_unknown")
    if terminals[0]["status"] != ExecutionStatus.SUCCEEDED:
        return None
    matches = [value for value in values if value["intent_digest"] == latest["digest"]]
    if len(matches) != 1:
        raise OperationRefusal("planning_result_missing")
    return _verified_result(matches[0], latest, terminals[0])


def _validate_all_results(values: list[JsonObject], history: list[JsonObject]) -> None:
    for value in values:
        intents = [
            row
            for row in history
            if row["event"] == "intent" and row["digest"] == value["intent_digest"]
        ]
        terminals = [
            row
            for row in history
            if row["event"] == "terminal" and row["intent_digest"] == value["intent_digest"]
        ]
        if len(intents) != 1 or len(terminals) != 1:
            raise OperationRefusal("planning_result_terminal_unproven")
        _verified_result(value, intents[0], terminals[0])


def planning_result_for_execution(store: Store, task: str, execution: str) -> PlanningResult | None:
    """Legacy receipts remain usable only when no operation owns their execution."""
    history = _history(store)
    values = _result_rows(store, task)
    _validate_all_results(values, history)
    intents = [
        row for row in history if row["event"] == "intent" and row["execution_id"] == execution
    ]
    if not intents:
        row = store.conn.execute(
            "SELECT result FROM executions WHERE id=?", (execution,)
        ).fetchone()
        if row is not None and str(row["result"]).startswith("planning_result:"):
            raise OperationRefusal("planning_result_intent_missing")
        return None
    if len(intents) != 1 or intents[0]["task_id"] != task:
        raise OperationRefusal("planning_result_identity_changed")
    return _prior_result(store, intents[0], history)


def planning_receipt_matches_result(
    store: Store, task: str, role: str, receipt: JsonObject
) -> bool:
    """All consumers join operation-owned receipts; genuine legacy evidence stays separate."""
    execution = receipt.get("execution_id")
    if not isinstance(execution, str):
        return False
    try:
        retained = planning_result_for_execution(store, task, execution)
    except OperationRefusal:
        return False
    if retained is None:
        return True
    return bool(
        retained.artifact_digest == receipt.get("artifact_digest")
        and retained.inputs.role == role
        and retained.inputs.baseline_sha == receipt.get("baseline_sha")
        and retained.inputs.contract_digest == receipt.get("contract_digest")
        and (
            role != "CHALLENGER" or retained.inputs.plan_digest == receipt.get("planning_spec_hash")
        )
        and all(
            retained.command[key] == receipt.get(key)
            for key in ("provider", "command_digest", "alias_digests")
        )
        and all(
            retained.command.get(key) == receipt.get(key)
            for key in _OPTIONAL_RESULT_FIELDS
        )
    )


def _same_authority(left: OperationInputs, right: OperationInputs) -> bool:
    """Role and artifact transitions never change the underlying authority."""
    return bool(
        replace(
            left,
            role=right.role,
            plan_digest=None,
            challenge_digest=None,
            authorization_digest=None,
        )
        == replace(right, plan_digest=None, challenge_digest=None, authorization_digest=None)
    )


def planning_authorizations(store: Store) -> list[JsonObject]:
    fields = {
        "version",
        "reason",
        "task_id",
        "role",
        "predecessor_operation",
        "old_inputs_digest",
        "new_inputs_digest",
        "proof",
        "receipt_digest",
    }
    values: list[JsonObject] = []
    seen: set[str] = set()
    for row in store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid", (AUTH_EVENT,)
    ):
        value = json.loads(row["payload"], object_pairs_hook=_unique)
        if (
            not isinstance(value, dict)
            or set(value) != fields
            or type(value["version"]) is not int
            or value["version"] != 1
        ):
            raise OperationRefusal("planning_authorization_invalid")
        if value["reason"] not in {
            "BASELINE_REPLAN",
            "CONTRACT_REPLAN",
            "PLAN_REVISION",
            "RECHALLENGE",
            "MIGRATE_PROTOCOL3",
            "ANSWERED_REVISION",
        } or value[
            "role"
        ] not in {
            "PLANNER",
            "CHALLENGER",
        }:
            raise OperationRefusal("planning_authorization_invalid")
        if value["receipt_digest"] != _digest(
            {key: item for key, item in value.items() if key != "receipt_digest"}
        ):
            raise OperationRefusal("planning_authorization_invalid")
        identity = _digest([value["task_id"], value["role"], value["new_inputs_digest"]])
        if identity in seen:
            raise OperationRefusal("planning_authorization_duplicate")
        seen.add(identity)
        values.append(value)
    return values


def _prior_result(store: Store, intent: JsonObject, history: list[JsonObject]) -> PlanningResult:
    values = [
        value
        for value in _result_rows(store, str(intent["task_id"]))
        if value["intent_digest"] == intent["digest"]
    ]
    terminals = [
        row
        for row in history
        if row["event"] == "terminal" and row["intent_digest"] == intent["digest"]
    ]
    if len(values) != 1 or len(terminals) != 1:
        raise OperationRefusal("planning_transition_predecessor_unproven")
    return _verified_result(values[0], intent, terminals[0])


def _baseline_proof(
    store: Store,
    current: OperationInputs,
    previous: JsonObject,
    history: list[JsonObject],
    *,
    upper_rowid: int | None = None,
) -> JsonObject:
    old = _input(previous["inputs"])
    if old.role == "PLANNER":
        prior = _prior_result(store, previous, history)
        artifact = prior.artifact_digest
    else:
        terminals = [
            row
            for row in history
            if row["event"] == "terminal" and row["intent_digest"] == previous["digest"]
        ]
        if len(terminals) != 1 or terminals[0]["status"] not in (
            ExecutionStatus.SUCCEEDED,
            ExecutionStatus.FAILED,
            "NOT_STARTED",
        ):
            raise OperationRefusal("planning_transition_predecessor_unproven")
        if terminals[0]["status"] == ExecutionStatus.SUCCEEDED:
            _prior_result(store, previous, history)
        artifact = old.plan_digest
    stable_old = replace(
        old,
        baseline_sha=current.baseline_sha,
        candidate_sha=current.candidate_sha,
        contract_digest=current.contract_digest,
        plan_digest=current.plan_digest,
        challenge_digest=current.challenge_digest,
        authorization_digest=None,
    )
    if (
        stable_old != replace(current, authorization_digest=None)
        or (old.baseline_sha == current.baseline_sha and old.contract_digest == current.contract_digest)
        or old.workload_digest is not None
        or current.workload_digest is not None
        or current.candidate_sha != current.baseline_sha
        or current.challenge_digest is not None
        or current.approval_digest is not None
    ):
        raise OperationRefusal("planning_transition_authority_changed")
    if current.role == "PLANNER" and current.plan_digest is not None:
        raise OperationRefusal("planning_transition_authority_changed")
    expected = dict(
        task_id=current.task_id,
        artifact_digest=artifact,
        old_baseline=old.baseline_sha,
        new_baseline=current.baseline_sha,
        old_contract_digest=old.contract_digest,
        new_contract_digest=current.contract_digest,
    )
    prev_row = store.conn.execute(
        "SELECT rowid FROM audit_events WHERE event_type=? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.digest')=? "
        "ORDER BY rowid ASC LIMIT 1",
        (OP_EVENT, str(previous["digest"])),
    ).fetchone()
    if prev_row is None:
        raise OperationRefusal("planning_transition_predecessor_unproven")
    prev_rowid = int(prev_row["rowid"])
    rebind_id: str | None = None
    archive_after = prev_rowid
    if old.contract_digest != current.contract_digest:
        if upper_rowid is None:
            rebind_rows = store.conn.execute(
                "SELECT rowid, id, payload FROM audit_events WHERE event_type=? "
                "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
                "AND rowid > ? ORDER BY rowid ASC",
                ("task.contract_rebound", current.task_id, prev_rowid),
            ).fetchall()
        else:
            rebind_rows = store.conn.execute(
                "SELECT rowid, id, payload FROM audit_events WHERE event_type=? "
                "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
                "AND rowid > ? AND rowid < ? ORDER BY rowid ASC",
                ("task.contract_rebound", current.task_id, prev_rowid, upper_rowid),
            ).fetchall()
        expected_new = current.contract_digest
        for row in reversed(rebind_rows):
            payload = json.loads(row["payload"], object_pairs_hook=_unique)
            if payload.get("new_digest") != expected_new:
                break
            expected_new = payload.get("old_digest")
            if expected_new == old.contract_digest:
                rebind_id = str(rebind_rows[-1]["id"])
                archive_after = int(rebind_rows[-1]["rowid"])
                break
        if rebind_id is None:
            raise OperationRefusal("planning_transition_authority_changed")
    if upper_rowid is None:
        archive_rows = store.conn.execute(
            "SELECT rowid, id, payload FROM audit_events WHERE event_type=? "
            "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
            "AND rowid > ? ORDER BY rowid ASC",
            ("planning.stale_spec_archived", current.task_id, archive_after),
        ).fetchall()
    else:
        archive_rows = store.conn.execute(
            "SELECT rowid, id, payload FROM audit_events WHERE event_type=? "
            "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
            "AND rowid > ? AND rowid < ? ORDER BY rowid ASC",
            ("planning.stale_spec_archived", current.task_id, archive_after, upper_rowid),
        ).fetchall()
    matches = [
        row
        for row in archive_rows
        if json.loads(row["payload"], object_pairs_hook=_unique) == expected
    ]
    if not matches:
        raise OperationRefusal("planning_transition_archive_missing")
    archive_id = str(matches[0]["id"])
    proof: JsonObject = dict(archive_id=archive_id, archive_digest=_digest(expected))
    if rebind_id is not None:
        proof["contract_rebind_id"] = rebind_id
    if current.role == "CHALLENGER":
        planners = [
            row
            for row in history
            if row["event"] == "intent"
            and _input(row["inputs"]).scope == (current.task_id, "PLANNER")
        ]
        if not planners:
            raise OperationRefusal("planning_transition_plan_missing")
        planner = _input(planners[-1]["inputs"])
        result = _prior_result(store, planners[-1], history)
        if not _same_authority(planner, current) or result.artifact_digest != current.plan_digest:
            raise OperationRefusal("planning_transition_plan_changed")
        proof["planner_intent"] = planners[-1]["digest"]
    return proof


def _transition_payload(
    store: Store,
    current: OperationInputs,
    previous: JsonObject,
    history: list[JsonObject],
    *,
    upper_rowid: int | None = None,
) -> JsonObject:
    old = _input(previous["inputs"])
    if old.baseline_sha != current.baseline_sha or old.contract_digest != current.contract_digest:
        reason = "BASELINE_REPLAN" if old.baseline_sha != current.baseline_sha else "CONTRACT_REPLAN"
        proof = _baseline_proof(store, current, previous, history, upper_rowid=upper_rowid)
    elif current.role == "CHALLENGER" and current.challenge_digest is not None:
        reason, proof = "MIGRATE_PROTOCOL3", _migration_proof(store, current, previous, history)
    else:
        reason, proof = _revision_proof(store, current, previous, history)
    value: JsonObject = dict(
        version=1,
        reason=reason,
        task_id=current.task_id,
        role=current.role,
        predecessor_operation=previous["operation_digest"],
        old_inputs_digest=_digest(previous["inputs"]),
        new_inputs_digest=_digest(_raw_inputs(current)),
        proof=proof,
    )
    value["receipt_digest"] = _digest(value)
    return value


def _migration_proof(
    store: Store, current: OperationInputs, previous: JsonObject, history: list[JsonObject]
) -> JsonObject:
    old = _input(previous["inputs"])
    prior = _prior_result(store, previous, history)
    original = freeze_planning_challenge(prior.payload)
    planner = _prior_result(store, _latest_role(history, current.task_id, "PLANNER"), history)
    if (
        current.role != "CHALLENGER"
        or original.version != 1
        or current.challenge_digest != original.digest
        or old.challenge_digest is not None
        or replace(old, challenge_digest=current.challenge_digest, authorization_digest=None)
        != replace(current, authorization_digest=None)
        or current.approval_digest is not None
        or not _same_authority(planner.inputs, current)
        or planner.artifact_digest != current.plan_digest
        or original.challenge.planner_provider != planner.command["provider"]
        or set(prior.command["alias_digests"]) & set(planner.command["alias_digests"])
    ):
        raise OperationRefusal("planning_migration_not_authorized")
    authority = _digest({
        "task_id": current.task_id,
        "repository": current.repository,
        "baseline_sha": current.baseline_sha,
        "contract_digest": current.contract_digest,
        "workload_digest": current.workload_digest,
    })
    new_digest = _digest(_raw_inputs(current))
    for receipt in planning_authorizations(store):
        if not isinstance(receipt["proof"], dict):
            raise OperationRefusal("planning_authorization_invalid")
        if (
            receipt["reason"] == "MIGRATE_PROTOCOL3"
            and receipt["proof"].get("authority_digest") == authority
            and receipt["new_inputs_digest"] != new_digest
        ):
            raise OperationRefusal("planning_migration_exhausted")
    return {
        "authority_digest": authority,
        "challenger_intent": previous["digest"],
        "original_execution": prior.execution_id,
        "original_artifact": original.digest,
        "planning_spec_hash": current.plan_digest,
        "target_protocol": 3,
    }



def _latest_role(history: list[JsonObject], task: str, role: str) -> JsonObject:
    matches = [
        row
        for row in history
        if row["event"] == "intent" and _input(row["inputs"]).scope == (task, role)
    ]
    if not matches:
        raise OperationRefusal("planning_transition_predecessor_unproven")
    return matches[-1]


def _revision_proof(
    store: Store, current: OperationInputs, previous: JsonObject, history: list[JsonObject]
) -> tuple[str, JsonObject]:
    old = _input(previous["inputs"])
    if (
        replace(
            old,
            plan_digest=current.plan_digest,
            challenge_digest=current.challenge_digest,
            authorization_digest=None,
        )
        != replace(current, authorization_digest=None)
        or current.approval_digest is not None
    ):
        raise OperationRefusal("planning_transition_authority_changed")
    prior = _prior_result(store, previous, history)
    if current.role == "PLANNER":
        return _planner_revision_proof(store, current, previous, prior, history)
    return "RECHALLENGE", _rechallenge_proof(store, current, previous, prior, history)


def _planner_revision_proof(
    store: Store,
    current: OperationInputs,
    previous: JsonObject,
    prior: PlanningResult,
    history: list[JsonObject],
) -> tuple[str, JsonObject]:
    from .spec_planning import MAX_AUTOMATIC_PLANNING_REVISIONS

    challenger = _latest_role(history, current.task_id, "CHALLENGER")
    result = _prior_result(store, challenger, history)
    challenge = freeze_planning_challenge(result.payload).challenge
    if (
        not _same_authority(_input(challenger["inputs"]), current)
        or prior.artifact_digest != current.plan_digest
        or result.artifact_digest != current.challenge_digest
        or challenge.planning_spec_hash != current.plan_digest
        or challenge.required_decisions
        or challenge.planner_provider != prior.command["provider"]
    ):
        raise OperationRefusal("planning_revision_not_authorized")
    if set(result.command["alias_digests"]) & set(prior.command["alias_digests"]):
        raise OperationRefusal("planning_roles_not_independent")
    answered = _answered_revision_proof(store, current, challenger, result) if challenge.decision_requests else None
    if answered is None and challenge.verdict != "revise":
        raise OperationRefusal("planning_revision_not_authorized")
    authorities = {
        row["receipt_digest"]
        for row in planning_authorizations(store)
        if row["reason"] in {"PLAN_REVISION", "ANSWERED_REVISION"}
    }
    rounds = {
        _input(row["inputs"]).authorization_digest
        for row in history
        if row["event"] == "intent"
        and _input(row["inputs"]).scope == current.scope
        and _input(row["inputs"]).baseline_sha == current.baseline_sha
        and _input(row["inputs"]).contract_digest == current.contract_digest
        and _input(row["inputs"]).workload_digest == current.workload_digest
        and _input(row["inputs"]).authorization_digest in authorities
    }
    if len(rounds) >= MAX_AUTOMATIC_PLANNING_REVISIONS:
        raise OperationRefusal("planning_revision_exhausted")
    return ("ANSWERED_REVISION" if answered is not None else "PLAN_REVISION"), {
        **({"planner_intent": previous["digest"]} if previous is not None else {}),
        "challenger_intent": challenger["digest"],
        "revision_round": len(rounds) + 1,
        **(answered or {}),
    }


def _rechallenge_proof(
    store: Store,
    current: OperationInputs,
    previous: JsonObject,
    prior: PlanningResult,
    history: list[JsonObject],
) -> JsonObject:
    old = _input(previous["inputs"])
    planner = _latest_role(history, current.task_id, "PLANNER")
    planned = _input(planner["inputs"])
    result = _prior_result(store, planner, history)
    if not _same_authority(planned, current):
        raise OperationRefusal("planning_transition_authority_changed")
    if (
        planned.baseline_sha,
        planned.contract_digest,
        planned.workload_digest,
        planned.plan_digest,
        planned.challenge_digest,
        result.artifact_digest,
    ) != (
        current.baseline_sha,
        current.contract_digest,
        current.workload_digest,
        old.plan_digest,
        prior.artifact_digest,
        current.plan_digest,
    ):
        raise OperationRefusal("planning_transition_authority_changed")
    if current.challenge_digest is not None or not any(
        row["reason"] in {"PLAN_REVISION", "ANSWERED_REVISION"} and row["receipt_digest"] == planned.authorization_digest
        for row in planning_authorizations(store)
    ):
        raise OperationRefusal("planning_revision_not_authorized")
    matches = []
    for row in store.task_audit_events("planning.spec_revision_completed", current.task_id):
        data = json.loads(row["payload"], object_pairs_hook=_unique)
        if isinstance(data, dict) and (
            data.get("from_spec_hash"),
            data.get("challenge_hash"),
            data.get("to_spec_hash"),
        ) == (old.plan_digest, prior.artifact_digest, current.plan_digest):
            matches.append((row["id"], data))
    if not matches:
        raise OperationRefusal("planning_revision_publication_unproven")
    return dict(
        planner_intent=planner["digest"],
        revision_event=matches[0][0],
        revision_digest=_digest(matches[0][1]),
    )


def authorize_planning_transition(
    store: Store, current: OperationInputs, previous: JsonObject, history: list[JsonObject]
) -> OperationInputs:
    """Called inside the reservation transaction; a changed hash is never permission."""
    if any(
        row["event"] == "intent" and _raw_inputs(_input(row["inputs"])) == _raw_inputs(current)
        for row in history
    ):
        raise OperationRefusal("planning_transition_repeated_authority")
    payload = _transition_payload(store, current, previous, history)
    existing = [
        row
        for row in planning_authorizations(store)
        if row["new_inputs_digest"] == payload["new_inputs_digest"]
    ]
    if existing and existing != [payload]:
        raise OperationRefusal("planning_authorization_conflict")
    if not existing:
        store.add_audit_event(AUTH_EVENT, payload)
    return replace(current, authorization_digest=str(payload["receipt_digest"]))


def validate_planning_transition(
    store: Store, value: JsonObject, records: list[JsonObject]
) -> None:
    current = _input(value["inputs"])
    matches = [
        row
        for row in planning_authorizations(store)
        if row["receipt_digest"] == current.authorization_digest
    ]
    if len(matches) != 1:
        raise OperationRefusal("planning_authorization_missing")
    # All retries validate against the same predecessor, before the first authorized intent.
    first = next(
        (
            index
            for index, row in enumerate(records)
            if row["event"] == "intent" and row["operation_digest"] == value["operation_digest"]
        ),
        len(records),
    )
    history = records[:first]
    predecessors = [
        row
        for row in history
        if row["event"] == "intent" and _input(row["inputs"]).scope == current.scope
    ]
    auth_row = store.conn.execute(
        "SELECT rowid FROM audit_events WHERE event_type=? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.receipt_digest')=? "
        "ORDER BY rowid ASC LIMIT 1",
        (AUTH_EVENT, str(current.authorization_digest)),
    ).fetchone()
    upper_rowid = int(auth_row["rowid"]) if auth_row is not None else None
    expected = (
        _transition_payload(store, current, predecessors[-1], history, upper_rowid=upper_rowid)
        if predecessors
        else _initial_transition_payload(store, current, history)
    )
    if expected != matches[0]:
        raise OperationRefusal("planning_authorization_invalid")
    if not predecessors and current.role == "CHALLENGER":
        planner = _legacy_for_inputs(store, current)["planner"]["receipt"]
        if (value["command"]["provider"] == planner["provider"]
                or set(value["command"]["alias_digests"]) & set(planner["alias_digests"])):
            raise OperationRefusal("planning_roles_not_independent")


def validate_legacy_dispatch(store, inputs, command):
    if inputs.role != "CHALLENGER" or inputs.challenge_digest is None:
        return
    receipts = [row for row in planning_authorizations(store)
                if row["receipt_digest"] == inputs.authorization_digest]
    if len(receipts) == 1 and receipts[0]["proof"].get("legacy_proof"):
        planner = _legacy_for_inputs(store, inputs)["planner"]["receipt"]
        if (command["provider"] == planner["provider"]
                or set(command["alias_digests"]) & set(planner["alias_digests"])):
            raise OperationRefusal("planning_roles_not_independent")
