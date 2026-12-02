"""One receipt-backed objective decision shared by runtime delivery boundaries."""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .autonomy.gitfacts import GitFacts
from .config import StageMeshConfig, load_config
from .contracts import BoundChangeContract, ContractError, bound_contract_from_record
from .objective_attachment import (
    ObjectiveAttachmentError,
    _actor,
    _artifact_receipt,
    _canonical,
    _decode,
    _digest,
    _plan_and_challenge,
    current_attachment,
)
from .objective_governance import (
    EVALUATION_RECORDED,
    FrozenObjectiveChallenge,
    FrozenObjectiveEvaluation,
    FrozenObjectivePlan,
    ObjectiveGovernanceError,
    _objective_root,
    _require_safe_path,
    load_objective_evaluation,
)
from .persistence import Store
from .review import _review_pair_verified, adverse_gate, independent_review_verified
from .validation import contract_with_current_profile_gates

DECISION_EVENT = "objective.delivery_decided"
REFERENCE_FIELDS = {"version", "task_id", "candidate_sha", "kind", "evidence_digest"}
JsonObject = dict[str, object]


@dataclass(frozen=True)
class ObjectiveDeliveryDecision:
    allowed: bool
    reason: str
    detail: str
    owner: str | None
    receipt_digest: str


class _Refusal(ValueError):
    def __init__(self, detail: str, reason: str = "objective_evidence_invalid"):
        super().__init__(detail)
        self.reason = reason


def _evidence(row: dict[str, object]) -> JsonObject:
    return {key: _decode(str(row[key])) if key == "payload" else row[key]
            for key in ("task_id", "candidate_sha", "kind", "status", "payload")}


def evidence_reference(row: dict[str, object]) -> str:
    """Encode an existing Store row; the decision independently verifies it."""
    content = _evidence(row)
    return str(_canonical({"version": 1, "task_id": content["task_id"], "candidate_sha": content["candidate_sha"],
                           "kind": content["kind"], "evidence_digest": _digest(content)}))


def _evaluation(store: Store, project: Path, plan: FrozenObjectivePlan, challenge: FrozenObjectiveChallenge,
                candidate: str, inputs: JsonObject) -> FrozenObjectiveEvaluation:
    directory = _objective_root(project, plan.plan.objective_id) / "evaluations"
    _require_safe_path(project, directory)
    matches: list[FrozenObjectiveEvaluation] = []
    artifacts: list[JsonObject] = []
    inputs["evaluation_artifacts"] = artifacts
    for path in sorted(directory.glob(f"{plan.plan.revision:04d}-*.json")):
        _require_safe_path(project, path)
        artifacts.append({"path": path.name, "content_digest": _digest(path.read_text(encoding="utf-8"))})
        frozen = load_objective_evaluation(path, plan, challenge)
        _artifact_receipt(store, project, EVALUATION_RECORDED, plan.plan.objective_id, frozen.digest, plan.plan.revision, "evaluation")
        if frozen.evaluation.candidate_sha == candidate:
            matches.append(frozen)
    if not artifacts:
        raise _Refusal("No evaluation exists for the current plan and candidate", "objective_evaluation_missing")
    if len(matches) != 1:
        raise _Refusal("Current candidate evaluation is absent or ambiguous")
    inputs["evaluation_digest"] = matches[0].digest
    inputs["evaluation"] = json.loads(matches[0].canonical_json)
    return matches[0]


def _implementers(store: Store, tasks: tuple[str, ...]) -> set[str]:
    actors: set[str] = set()
    for task in tasks:
        actors.update(_actor(row[0]) for row in store.conn.execute(
            "SELECT actor FROM executions WHERE task_id=? AND kind='IMPLEMENTATION'", (task,)))
        actors.update(_actor(row[0]) for row in store.conn.execute("SELECT produced_by FROM candidates WHERE task_id=?", (task,)))
        for row in store.conn.execute("SELECT payload FROM evidence WHERE task_id=? AND kind='REVIEW'", (task,)):
            payload = _decode(row[0])
            if "implementer_provider" in payload:
                actors.add(_actor(payload["implementer_provider"]))
    if not actors:
        raise _Refusal("Implementation identities are unavailable")
    return actors


def _binding(store: Store, task: str, candidate: str) -> BoundChangeContract:
    record, current = store.contract_binding(task, candidate), store.task_contract(task)
    if record is None or current is None:
        raise _Refusal("A plan task lacks its current contract binding")
    for item in (record, current):
        if type(item["version"]) is not int:
            raise _Refusal("Contract version is not an integer")
        _decode(item["canonical_json"])
    bound, task_bound = bound_contract_from_record(dict(record)), bound_contract_from_record(dict(current))
    if (bound.digest, bound.baseline_sha) != (task_bound.digest, store.task_baseline(task)):
        raise _Refusal("A plan task's candidate contract or baseline is stale")
    if bound.baseline_sha != task_bound.baseline_sha:
        raise _Refusal("A plan task's frozen contract baseline is stale")
    return bound


def _execution(store: Store, row: sqlite3.Row, actor: str, recovery_trace: JsonObject | None = None) -> sqlite3.Row:
    executions = store.conn.execute(
        "SELECT * FROM executions WHERE task_id=? AND candidate_sha=? AND kind=? ORDER BY started_at DESC,rowid DESC",
        (row["task_id"], row["candidate_sha"], row["kind"]),
    ).fetchall()
    if recovery_trace is not None:
        executions = _landing_retry_execution(store, row, executions, recovery_trace)
    if not executions:
        raise _Refusal("Successful evidence has no recorded execution")
    latest: sqlite3.Row = executions[0]
    if latest["status"] != "SUCCEEDED" or _actor(latest["actor"]) != _actor(actor):
        raise _Refusal("Latest evidence execution is unsuccessful or has a different actor")
    if not latest["started_at"] <= row["created_at"] <= latest["updated_at"]:
        raise _Refusal("Evidence was not recorded within its successful execution")
    return latest


def _landing_retry_execution(store: Store, evidence: sqlite3.Row, executions: list[sqlite3.Row], trace: JsonObject) -> list[sqlite3.Row]:
    skipped = []
    for execution in executions:
        if execution['started_at'] <= evidence['created_at']:
            break
        if (execution['actor'] != 'stagemesh-supervisor' or execution['status'] != 'FAILED'
                or execution['result'] != 'landing_not_verified'):
            raise _Refusal('Landing verification has an unknown or non-retryable outcome')
        emitted = store.conn.execute("SELECT 1 FROM evidence WHERE task_id=? AND candidate_sha=? AND kind='INTEGRATION' AND created_at>=? AND created_at<=? LIMIT 1",
                                      (evidence['task_id'], evidence['candidate_sha'], execution['started_at'], execution['updated_at'])).fetchone()
        if emitted is not None:
            raise _Refusal('Failed landing verification emitted evidence; reconciliation required')
        skipped.append(dict(execution))
    trace['landing_verification_failures'] = skipped
    if len(skipped) != 1:
        raise _Refusal('Landing verification recovery requires exactly one completed read-only failure; retry exhausted or absent')
    return executions[1:]


def _validation(store: Store, project: Path, row: sqlite3.Row, payload: JsonObject, bound: BoundChangeContract, trace: JsonObject) -> None:
    contract, policy = contract_with_current_profile_gates(store, project, row["task_id"], bound)
    trace["current_profile_validation"] = policy
    if policy is not None and _canonical(payload.get("current_profile_validation")) != _canonical(policy):
        raise _Refusal("Validation does not bind the current additive profile policy")
    gates = payload.get("gates")
    if payload.get("validator") != "contract" or not isinstance(gates, list):
        raise _Refusal("Validation provenance is missing")
    names: set[str] = set()
    for gate in gates:
        if not isinstance(gate, dict) or not isinstance(gate.get("name"), str):
            raise _Refusal("Validation gate is malformed")
        if gate["name"] in names or gate.get("status") != "PASSED" or type(gate.get("returncode")) is not int or gate["returncode"] != 0:
            raise _Refusal("Validation gate is duplicated or unsuccessful")
        names.add(gate["name"])
    if not {gate.name for gate in contract.gates} <= names:
        raise _Refusal("Validation omitted a required contract gate")


def _review(store: Store, row: sqlite3.Row, payload: JsonObject, bound: BoundChangeContract, actors: set[str], config: StageMeshConfig) -> None:
    reviewer = _actor(payload.get("review_provider"))
    if not independent_review_verified(payload) or reviewer in actors:
        raise _Refusal("Review is not independent of the complete implementation lineage")
    role_fields = {"review_roles", "review_role"}
    if config.require_independent_review or role_fields.intersection(payload):
        policy = config.adverse_review
        if not _review_pair_verified(store, row["task_id"], row["candidate_sha"], bound.digest, policy, payload):
            raise _Refusal("Required normal and adverse review provenance is incomplete")
        roles = payload.get("review_roles")
        if not isinstance(roles, dict) or any(_actor(item.get("provider")) in actors for item in roles.values()):
            raise _Refusal("A required review role conflicts with an implementer")
        if not adverse_gate(store, row["task_id"], row["candidate_sha"], bound.digest, policy).allowed:
            raise _Refusal("Current adverse review policy is not satisfied")
    _execution(store, row, reviewer)


def _integration_provenance(project: Path, payload: JsonObject, candidate: str, trace: JsonObject) -> str:
    integrator = payload.get("integrator")
    if integrator not in {"builtin", "pull_request_merge"} or payload.get("independent_review_verified") is not True or "integration_ref" not in payload:
        raise _Refusal("Integration provenance is missing")
    ref = payload["integration_ref"]
    if ref is None and integrator == "builtin":
        return "stagemesh-integrator"
    after = payload.get("integration_ref_after")
    if not isinstance(ref, str) or not ref.startswith("refs/heads/") or not isinstance(after, str) or not re.fullmatch(r"[0-9a-f]{40}", after):
        raise _Refusal("Integration reference identity is invalid")
    facts = GitFacts(project)
    current = facts.resolve(ref)
    trace["integration_observation"] = {"ref": ref, "recorded_tip": after, "current_tip": current}
    if current is None or not facts.is_ancestor(after, current):
        raise _Refusal("Recorded integration is not on the current branch")
    if integrator == "pull_request_merge":
        _merge_provenance(facts, payload, after)
        return "stagemesh-supervisor"
    method = payload.get("integration_method")
    if method not in {"already_integrated", "merge_ff_only", "update_ref_ff_only"} or not facts.is_ancestor(candidate, after):
        raise _Refusal("Integration ancestry does not contain the exact candidate")
    if method != "already_integrated" and after != candidate:
        raise _Refusal("Integration movement did not target the exact candidate")
    return "stagemesh-integrator"


def _merge_provenance(facts: GitFacts, payload: JsonObject, after: str) -> None:
    merged = payload.get("merge_commit_sha")
    if not isinstance(merged, str) or not re.fullmatch(r"[0-9a-f]{40}", merged) or not facts.is_ancestor(merged, after):
        raise _Refusal("Merged commit is not bound to the observed integration")
    if type(payload.get("pull_request")) is not int or int(str(payload["pull_request"])) < 1 or payload.get("merge_method") not in {"merge", "squash", "rebase", "ff-only"}:
        raise _Refusal("Pull request integration identity is invalid")


def _landing_receipt(store: Store, row: sqlite3.Row, payload: JsonObject, execution: sqlite3.Row, trace: JsonObject) -> None:
    if payload.get("integration_execution_id") != execution["id"]:
        raise _Refusal("Landing evidence lacks exact execution provenance")
    expected = {"task_id": row["task_id"], "candidate_sha": row["candidate_sha"],
                "integration_sha": payload["integration_ref_after"], "ref": payload["integration_ref"]}
    matches = []
    for event in store.conn.execute("SELECT * FROM audit_events WHERE event_type='autonomy.integrated' AND created_at>=? AND created_at<=? ORDER BY rowid",
                                    (execution["started_at"], row["created_at"])):
        observed = _decode(event["payload"])
        if observed.get("task_id") == row["task_id"]:
            matches.append(observed)
    trace["landing_verification_receipts"] = matches
    if len(matches) != 1 or _canonical(matches[0]) != _canonical(expected):
        raise _Refusal("Landing verification receipt is missing or ambiguous")


def _kind_semantics(store: Store, project: Path, row: sqlite3.Row, payload: JsonObject, bound: BoundChangeContract, actors: set[str], config: StageMeshConfig, trace: JsonObject, landing_recovery: bool = False) -> None:
    if payload.get("findings") != []:
        raise _Refusal("Successful evidence has unresolved or unreported findings")
    if row["kind"] == "VALIDATION":
        _validation(store, project, row, payload, bound, trace)
        _execution(store, row, "stagemesh-validator")
    elif row["kind"] == "REVIEW":
        _review(store, row, payload, bound, actors, config)
    elif row["kind"] == "INTEGRATION":
        actor = _integration_provenance(project, payload, str(row["candidate_sha"]), trace)
        execution = _execution(store, row, actor, trace if landing_recovery else None)
        if actor == "stagemesh-supervisor":
            _landing_receipt(store, row, payload, execution, trace)
    else:
        raise _Refusal("Evidence kind has no successful objective acceptance semantics")


def _latest_evidence(store: Store, task: str, candidate: str, kind: str, bound: BoundChangeContract,
                     actors: set[str], trace: JsonObject, project: Path, config: StageMeshConfig, landing_recovery: bool = False) -> JsonObject:
    rows = store.conn.execute("SELECT * FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? ORDER BY created_at DESC,rowid DESC",
                              (task, candidate, kind)).fetchall()
    trace[kind] = [{"content_digest": _digest(dict(row)), "status": row["status"]} for row in rows]
    if not rows or rows[0]["status"] != "PASSED":
        raise _Refusal(f"Plan task {task} lacks latest successful {kind} evidence")
    row = rows[0]
    content = _evidence(dict(row))
    payload = _decode(row["payload"])
    if any(_canonical(payload.get(key)) != _canonical(value) for key, value in bound.evidence_payload().items()):
        raise _Refusal("Evidence does not bind the exact candidate contract")
    _kind_semantics(store, project, row, payload, bound, actors, config, trace, landing_recovery)
    if sum(_digest(_evidence(dict(other))) == _digest(content) for other in rows) != 1:
        raise _Refusal("Matching Store evidence is ambiguous")
    return content


def _task_evidence(store: Store, plan: FrozenObjectivePlan, terminal: str, candidate: str, boundary: str,
                   actors: set[str], inputs: JsonObject, project: Path, config: StageMeshConfig) -> dict[tuple[str, str], JsonObject]:
    result: dict[tuple[str, str], JsonObject] = {}
    traces: list[JsonObject] = []
    inputs["tasks"] = traces
    for task in plan.plan.tasks:
        trace: JsonObject = {"task_id": task.id, "dependencies": list(task.dependencies), "criterion_ids": list(task.criterion_ids)}
        traces.append(trace)
        record = store.latest_candidate(task.id)
        task_row = store.get_task(task.id)
        trace["candidate"] = dict(record) if record else None
        trace["stage"] = task_row["stage"] if task_row else None
        if task_row is None or record is None or not record["durable_handoff"]:
            raise _Refusal("Plan task or durable candidate is missing")
        if task.id != terminal and task_row["stage"] != "DONE":
            raise _Refusal("A component task is not complete")
        if store.conn.execute("SELECT COUNT(*) FROM candidates WHERE task_id=? AND created_at=?", (task.id, record["created_at"])).fetchone()[0] != 1:
            raise _Refusal("Latest candidate identity is ambiguous")
        sha = str(record["sha"])
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) or (task.id == terminal and sha != candidate):
            raise _Refusal("Plan task candidate changed")
        bound = _binding(store, task.id, sha)
        trace["binding"] = bound.evidence_payload()
        trace["executions"] = [{"execution_id": row["id"], "kind": row["kind"], "status": row["status"], "actor": row["actor"],
                                "candidate_sha": row["candidate_sha"], "identity_digest": _digest(dict(row))}
                               for row in store.conn.execute("SELECT * FROM executions WHERE task_id=? ORDER BY rowid", (task.id,))]
        kinds = ("VALIDATION", "REVIEW") if task.id == terminal and boundary == "integration" else ("VALIDATION", "REVIEW", "INTEGRATION")
        for kind in kinds:
            result[(task.id, kind)] = _latest_evidence(store, task.id, sha, kind, bound, actors, trace, project, config,
                                                       task.id == terminal and boundary == 'landing_verification')
        if store.open_findings_for_candidate(task.id, sha):
            raise _Refusal("A plan task has unresolved findings")
    return result


def _references(plan: FrozenObjectivePlan, evaluation: FrozenObjectiveEvaluation, evidence: dict[tuple[str, str], JsonObject]) -> None:
    mapping = {task.id: task.criterion_ids for task in plan.plan.tasks}
    seen: set[str] = set()
    for criterion in evaluation.evaluation.criteria:
        for ref in criterion.evidence_refs:
            parsed = _decode(ref)
            if set(parsed) != REFERENCE_FIELDS or type(parsed.get("version")) is not int or parsed["version"] != 1 or _canonical(parsed) != ref:
                raise _Refusal("Criterion evidence reference is not canonical schema version 1")
            if ref in seen:
                raise _Refusal("Criterion evidence reference is duplicated")
            seen.add(ref)
            task, kind = str(parsed["task_id"]), str(parsed["kind"])
            content = evidence.get((task, kind))
            if criterion.criterion_id not in mapping.get(task, ()) or content is None:
                raise _Refusal("Criterion reference has no authorized plan task or evidence kind")
            if parsed["candidate_sha"] != content["candidate_sha"] or parsed["evidence_digest"] != _digest(content):
                raise _Refusal("Criterion reference is stale or does not identify current Store evidence")


def _collect(store: Store, project: Path, task: str, candidate: str, boundary: str, inputs: JsonObject) -> tuple[str, str]:
    attachment = current_attachment(store, project, task)
    if attachment is None:
        return "legacy", "No objective attachment or receipt exists"
    inputs["attachment"] = attachment
    plan, challenge = _plan_and_challenge(store, project, str(attachment["objective_id"]))
    inputs.update(plan_digest=plan.digest, challenge_digest=challenge.digest, plan_revision=plan.plan.revision)
    if plan.digest != attachment["plan_digest"] or plan.plan.revision != attachment["plan_revision"]:
        raise _Refusal("Objective plan changed while reading attachment authority")
    evaluation = _evaluation(store, project, plan, challenge, candidate, inputs)
    actors = _implementers(store, tuple(item.id for item in plan.plan.tasks))
    inputs["implementation_identities"] = sorted(actors)
    if evaluation.evaluation.evaluator_identity.casefold() in actors:
        raise _Refusal("Evaluator is a recorded implementer")
    if {actor.casefold() for actor in evaluation.evaluation.implementation_identities} != actors:
        raise _Refusal("Evaluation does not name the actual complete implementation lineage")
    config = load_config(project)
    inputs["review_policy"] = {"require_independent_review": config.require_independent_review, "adverse_policy_digest": config.adverse_review.digest()}
    evidence = _task_evidence(store, plan, task, candidate, boundary, actors, inputs, project, config)
    _references(plan, evaluation, evidence)
    if current_attachment(store, project, task) != attachment:
        raise _Refusal("Objective authority changed during evidence verification")
    reasons = {"ACHIEVED": "objective_achieved", "NOT_ACHIEVED": "objective_not_achieved", "INCONCLUSIVE": "objective_inconclusive"}
    return reasons[evaluation.evaluation.verdict], evaluation.evaluation.verdict


def _validate_decision_receipt(payload: JsonObject) -> None:
    fields = {"version", "task_id", "candidate_sha", "allowed", "reason", "detail", "owner", "inputs", "receipt_digest"}
    if set(payload) != fields or type(payload["version"]) is not int or payload["version"] != 1 or type(payload["allowed"]) is not bool:
        raise _Refusal("Decision receipt schema is invalid")
    if payload["receipt_digest"] != _digest({key: value for key, value in payload.items() if key != "receipt_digest"}):
        raise _Refusal("Decision receipt digest is invalid")
    inputs = payload["inputs"]
    if not isinstance(inputs, dict) or inputs.get("task_id") != payload["task_id"] or inputs.get("candidate_sha") != payload["candidate_sha"]:
        raise _Refusal("Decision receipt input identity is invalid")
    if inputs.get("boundary") not in {"integration", "delivery", "landing_verification"} or not isinstance(payload["detail"], str):
        raise _Refusal("Decision receipt boundary or detail is invalid")
    valid_reasons = {"objective_achieved", "objective_not_achieved", "objective_inconclusive", "objective_evaluation_missing", "objective_evidence_invalid"}
    if payload["reason"] not in valid_reasons or payload["allowed"] != (payload["reason"] == "objective_achieved"):
        raise _Refusal("Decision receipt outcome is invalid")
    if payload["owner"] != (None if payload["allowed"] else "design_requirements"):
        raise _Refusal("Decision receipt owner is invalid")


def _decision_history(store: Store, task: str) -> dict[str, JsonObject]:
    by_inputs: dict[str, JsonObject] = {}
    for row in store.conn.execute("SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid", (DECISION_EVENT,)):
        payload = _decode(row[0])
        if not isinstance(payload.get("task_id"), str) or not payload["task_id"]:
            raise _Refusal("Decision receipt has no task identity")
        _validate_decision_receipt(payload)
        if payload["task_id"] != task:
            continue
        key = str(_digest(payload["inputs"]))
        if key in by_inputs:
            raise _Refusal("Decision receipts duplicate or conflict for the same inputs")
        by_inputs[key] = payload
    return by_inputs


def _record(store: Store, inputs: JsonObject, reason: str, detail: str, *, record: bool) -> ObjectiveDeliveryDecision:
    allowed = reason == "objective_achieved"
    payload: JsonObject = {"version": 1, "task_id": inputs["task_id"], "candidate_sha": inputs["candidate_sha"],
                           "allowed": allowed, "reason": reason, "detail": detail, "owner": None if allowed else "design_requirements", "inputs": inputs}
    digest = _digest(payload)
    payload["receipt_digest"] = digest
    try:
        history = _decision_history(store, str(inputs["task_id"]))
        previous = history.get(str(_digest(inputs)))
        if previous is not None and _canonical(previous) != _canonical(payload):
            raise _Refusal("Decision history conflicts with recomputed identical inputs")
    except (ObjectiveAttachmentError, _Refusal, TypeError, KeyError) as exc:
        return ObjectiveDeliveryDecision(False, "objective_evidence_invalid", str(exc), "design_requirements", digest)
    if previous is None and record:
        store.conn.execute("INSERT INTO audit_events VALUES (?,?,?,?)", (str(uuid.uuid4()), DECISION_EVENT, _canonical(payload), time.time()))
    return ObjectiveDeliveryDecision(allowed, reason, detail, None if allowed else "design_requirements", digest)


def check_objective_delivery(store: Store, project: Path, task: str, candidate: str, *, boundary: str, record: bool = True) -> ObjectiveDeliveryDecision | None:
    """Recompute every input. The caller chooses a code-owned integration or delivery boundary."""
    if boundary not in {"integration", "delivery", "landing_verification"}:
        raise ValueError("unknown objective delivery boundary")
    inputs: JsonObject = {"task_id": task, "candidate_sha": candidate, "boundary": boundary}
    owned = not store.conn.in_transaction
    if owned:
        store.conn.execute("BEGIN IMMEDIATE" if record else "BEGIN")
    try:
        try:
            reason, detail = _collect(store, Path(project), task, candidate, boundary, inputs)
        except _Refusal as exc:
            reason, detail = exc.reason, str(exc)
        except (ObjectiveAttachmentError, ObjectiveGovernanceError, ContractError, ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
            reason, detail = "objective_evidence_invalid", str(exc)
        decision = None if reason == "legacy" else _record(store, inputs, reason, detail, record=record)
        if owned:
            store.conn.commit()
        return decision
    except BaseException:
        if owned:
            store.conn.rollback()
        raise


def objective_delivery_problem(store: Store, task: str, candidate: str | None, project: Path | None = None,
                               *, boundary: str = "delivery", record: bool = True) -> str | None:
    """Runtime adapter using the ledger's protected project, never a candidate worktree."""
    if project is None:
        database = Path(store.db_path).resolve()
        if database.parent.name != ".stagemesh":
            exists = store.conn.execute("SELECT 1 FROM audit_events WHERE event_type='objective.attachment_recorded' LIMIT 1").fetchone()
            return "objective_evidence_invalid" if exists else None
        project = database.parent.parent
    decision = check_objective_delivery(store, project, task, candidate or "", boundary=boundary, record=record)
    return decision.reason if decision is not None and not decision.allowed else None
