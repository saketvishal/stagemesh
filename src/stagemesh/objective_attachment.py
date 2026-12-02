"""Accountable, immutable links between terminal tasks and objective plans."""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .audit import record_audit
from .config import load_config
from .concurrency import IntegrationLockTimeout
from .objective_governance import (
    CHALLENGE_RECORDED,
    PLAN_RECORDED,
    FrozenObjectiveChallenge,
    FrozenObjectivePlan,
    _objective_root,
    _require_safe_path,
    load_objective_challenge,
    load_objective_lineage,
)
from .persistence import Store
from .spec_planning import BOUNDARY_PICKUP, PROVIDER_PROCESS_ENV, check_accountable_approval
from .stage_dispatch import connected_dispatch_database, stage_dispatch_lock
from .workload_preflight import WorkloadPreflightError, frozen_workload_selection_problem, preflight_workload, workload_identity

ATTACHMENT_EVENT = "objective.attachment_recorded"
PROJECTION_FIELDS = frozenset({
    "version", "attachment_digest", "previous_attachment_digest", "previous_receipt_digest", "repository", "task_id",
    "objective_id", "plan_digest", "plan_revision", "terminal_task_id", "contract_digest", "baseline_sha",
    "authority_digest", "approver_id", "receipt_id", "workload_selection_digest",
})
RECEIPT_FIELDS = PROJECTION_FIELDS | {"event", "recorded_at", "receipt_digest"}
DIGEST_FIELDS = ("attachment_digest", "plan_digest", "contract_digest", "authority_digest")
OPTIONAL_DIGEST_FIELDS = ("previous_attachment_digest", "previous_receipt_digest", "workload_selection_digest")
MAX_ATTACHMENTS = 100
JsonObject = dict[str, object]


class ObjectiveAttachmentError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _object(pairs: list[tuple[str, object]]) -> JsonObject:
    result: JsonObject = {}
    for key, value in pairs:
        if key in result:
            raise ObjectiveAttachmentError("objective_duplicate_key")
        result[key] = value
    return result


def _decode(text: str) -> JsonObject:
    if len(text) > 64_000:
        raise ObjectiveAttachmentError("objective_attachment_too_large")
    try:
        payload = json.loads(text, object_pairs_hook=_object)
    except json.JSONDecodeError as exc:
        raise ObjectiveAttachmentError("objective_attachment_json_invalid") from exc
    if not isinstance(payload, dict):
        raise ObjectiveAttachmentError("objective_attachment_invalid")
    return payload


def _hex(value: object, length: int = 64) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{" + str(length) + "}", value) is not None


def _identifier(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", value) is None:
        raise ObjectiveAttachmentError("objective_identifier_invalid")
    return value


def _projection(payload: JsonObject) -> JsonObject:
    return {key: payload[key] for key in PROJECTION_FIELDS}


def _attachment_digest(payload: JsonObject) -> str:
    return _digest({key: payload[key] for key in PROJECTION_FIELDS - {"attachment_digest", "receipt_id"}})


def _validate_identity(payload: JsonObject) -> None:
    if type(payload["version"]) is not int or payload["version"] != 2:
        raise ObjectiveAttachmentError("objective_attachment_version_unsupported")
    revision = payload["plan_revision"]
    if type(revision) is not int or int(str(revision)) < 1:
        raise ObjectiveAttachmentError("objective_plan_revision_invalid")
    for key in ("task_id", "objective_id", "terminal_task_id", "receipt_id"):
        _identifier(payload[key])
    repository, approver = payload["repository"], payload["approver_id"]
    if not isinstance(repository, str) or re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", repository) is None:
        raise ObjectiveAttachmentError("objective_repository_invalid")
    if not isinstance(approver, str) or not approver or approver.strip() != approver or len(approver) > 200:
        raise ObjectiveAttachmentError("objective_approver_invalid")
    if not (_hex(payload["baseline_sha"], 40) or _hex(payload["baseline_sha"], 64)):
        raise ObjectiveAttachmentError("objective_baseline_invalid")


def _validate(payload: JsonObject, *, receipt: bool) -> None:
    if set(payload) != (RECEIPT_FIELDS if receipt else PROJECTION_FIELDS):
        raise ObjectiveAttachmentError("objective_attachment_fields_invalid")
    _validate_identity(payload)
    if any(not _hex(payload[key]) for key in DIGEST_FIELDS):
        raise ObjectiveAttachmentError("objective_attachment_digest_invalid")
    if any(payload[key] is not None and not _hex(payload[key]) for key in OPTIONAL_DIGEST_FIELDS):
        raise ObjectiveAttachmentError("objective_predecessor_invalid")
    if (payload["previous_attachment_digest"] is None) != (payload["previous_receipt_digest"] is None):
        raise ObjectiveAttachmentError("objective_predecessor_pair_invalid")
    if payload["attachment_digest"] != _attachment_digest(payload):
        raise ObjectiveAttachmentError("objective_attachment_digest_mismatch")
    if receipt:
        _validate_receipt(payload)


def _validate_receipt(payload: JsonObject) -> None:
    if payload["event"] != "objective_attachment_recorded":
        raise ObjectiveAttachmentError("objective_receipt_event_invalid")
    recorded = payload["recorded_at"]
    if not isinstance(recorded, str) or re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", recorded) is None:
        raise ObjectiveAttachmentError("objective_receipt_time_invalid")
    try:
        datetime.strptime(recorded, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise ObjectiveAttachmentError("objective_receipt_time_invalid") from exc
    if payload["receipt_digest"] != _digest({key: value for key, value in payload.items() if key != "receipt_digest"}):
        raise ObjectiveAttachmentError("objective_receipt_digest_mismatch")


def _directory(project: Path, task: str) -> Path:
    _identifier(task)
    directory = Path(project).resolve() / ".stagemesh/objective-delivery" / hashlib.sha256(task.encode()).hexdigest()
    _require_safe_path(Path(project).resolve(), directory)
    return directory


def _receipts(store: Store, task: str) -> list[JsonObject]:
    found = []
    for row in store.conn.execute("SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid", (ATTACHMENT_EVENT,)):
        value = _decode(row["payload"])
        _identifier(value.get("task_id"))  # malformed scope cannot disappear behind a payload filter
        if value["task_id"] != task:
            continue
        _validate(value, receipt=True)
        found.append(value)
        if len(found) > MAX_ATTACHMENTS:
            raise ObjectiveAttachmentError("objective_attachment_history_exhausted")
    return found


def _ordered_chain(receipts: list[JsonObject], task: str) -> list[JsonObject]:
    if not receipts:
        return []
    by_digest = {str(row["attachment_digest"]): row for row in receipts}
    if len(by_digest) != len(receipts) or len({row["receipt_id"] for row in receipts}) != len(receipts):
        raise ObjectiveAttachmentError("objective_attachment_duplicate_receipt")
    roots = [row for row in receipts if row["previous_attachment_digest"] is None]
    if len(roots) != 1:
        raise ObjectiveAttachmentError("objective_attachment_root_invalid")
    chain = [roots[0]]
    while len(chain) <= len(receipts):
        successors = [row for row in receipts if row["previous_attachment_digest"] == chain[-1]["attachment_digest"]]
        if not successors:
            break
        if len(successors) != 1 or successors[0] in chain:
            raise ObjectiveAttachmentError("objective_attachment_fork_or_cycle")
        _check_edge(chain[-1], successors[0], task)
        chain.append(successors[0])
    if len(chain) != len(receipts):
        raise ObjectiveAttachmentError("objective_attachment_chain_incomplete")
    return chain


def _check_edge(previous: JsonObject, following: JsonObject, task: str) -> None:
    if following["previous_receipt_digest"] != previous["receipt_digest"]:
        raise ObjectiveAttachmentError("objective_predecessor_receipt_mismatch")
    fixed = ("repository", "task_id", "objective_id", "terminal_task_id", "workload_selection_digest")
    if previous["task_id"] != task or any(following[key] != previous[key] for key in fixed):
        raise ObjectiveAttachmentError("objective_attachment_authority_repointed")


def _read_chain(store: Store, project: Path, task: str, *, recover_leaf: bool = False) -> list[JsonObject]:
    directory = _directory(project, task)
    chain = _ordered_chain(_receipts(store, task), task)
    expected = {str(row["attachment_digest"]) + ".json": row for row in chain}
    paths = list(directory.iterdir()) if directory.exists() else []
    for path in paths:
        _require_safe_path(project.resolve(), path)
        if path.name not in expected or not path.is_file():
            raise ObjectiveAttachmentError("objective_attachment_unreceipted_projection")
        payload = _decode(path.read_text(encoding="utf-8"))
        _validate(payload, receipt=False)
        if _canonical(payload) != _canonical(_projection(expected[path.name])):
            raise ObjectiveAttachmentError("objective_attachment_projection_mismatch")
    missing = set(expected) - {path.name for path in paths}
    allowed = {str(chain[-1]["attachment_digest"]) + ".json"} if chain and recover_leaf else set()
    if missing - allowed:
        raise ObjectiveAttachmentError("objective_attachment_projection_missing")
    return chain


def _artifact_receipt(store: Store, project: Path, event: str, objective: str, digest: str, revision: int, kind: str) -> None:
    rows = store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type=? "
        "AND json_extract(payload,'$.objective_id')=? AND json_extract(payload,'$.artifact_digest')=?",
        (event, objective, digest),
    ).fetchall()
    if len(rows) != 1:
        raise ObjectiveAttachmentError("objective_artifact_receipt_missing_or_ambiguous")
    expected = {"objective_id": objective, "revision": revision, "artifact_kind": kind, "artifact_digest": digest,
                "path": (_objective_root(project, objective) / (kind + "s") / f"{revision:04d}-{digest[:16]}.json").relative_to(project).as_posix()}
    if _canonical(_decode(rows[0]["payload"])) != _canonical(expected):
        raise ObjectiveAttachmentError("objective_artifact_receipt_mismatch")


def _plan_and_challenge(store: Store, project: Path, objective: str) -> tuple[FrozenObjectivePlan, FrozenObjectiveChallenge]:
    plans = load_objective_lineage(project, objective)
    if not plans:
        raise ObjectiveAttachmentError("objective_plan_missing")
    for historical in plans:
        _artifact_receipt(store, project, PLAN_RECORDED, objective, historical.digest, historical.plan.revision, "plan")
        if historical.plan.revision > 1:
            _artifact_receipt(store, project, CHALLENGE_RECORDED, objective, str(historical.plan.responds_to_challenge_hash), historical.plan.revision - 1, "challenge")
    plan = plans[-1]
    directory = _objective_root(project, objective) / "challenges"
    _require_safe_path(project, directory)
    matches = []
    for path in directory.glob(f"{plan.plan.revision:04d}-*.json"):
        _require_safe_path(project, path)
        challenge = load_objective_challenge(path, plan)
        _artifact_receipt(store, project, CHALLENGE_RECORDED, objective, challenge.digest, plan.plan.revision, "challenge")
        matches.append(challenge)
    if len(matches) != 1 or matches[0].challenge.verdict != "accept":
        raise ObjectiveAttachmentError("objective_accepted_challenge_missing_or_ambiguous")
    return plan, matches[0]


def _terminal(plan: FrozenObjectivePlan, task: str) -> None:
    tasks = {item.id: item for item in plan.plan.tasks}
    dependencies = {dep for item in tasks.values() for dep in item.dependencies}
    if set(tasks) - dependencies != {task}:
        raise ObjectiveAttachmentError("objective_task_not_unique_terminal")
    reached: set[str] = set()
    pending = [task]
    while pending:
        current = pending.pop()
        if current not in reached:
            reached.add(current)
            pending.extend(tasks[current].dependencies)
    if reached != set(tasks):
        raise ObjectiveAttachmentError("objective_terminal_does_not_cover_plan")


def _actor(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or value.strip() != value:
        raise ObjectiveAttachmentError("objective_execution_identity_missing")
    return value.casefold()


def _review_actors(payload: JsonObject) -> set[str]:
    actors = {_actor(payload[key]) for key in ("review_provider", "provider") if key in payload}
    roles = payload.get("review_roles", {})
    if not isinstance(roles, dict):
        raise ObjectiveAttachmentError("objective_review_identity_invalid")
    for role in roles.values():
        if not isinstance(role, dict):
            raise ObjectiveAttachmentError("objective_review_identity_invalid")
        actors.add(_actor(role.get("provider")))
    if not actors:
        raise ObjectiveAttachmentError("objective_review_identity_missing")
    if "implementer_provider" in payload:
        actors.add(_actor(payload["implementer_provider"]))
    return actors


def _actors(store: Store, tasks: tuple[str, ...]) -> set[str]:
    actors: set[str] = set()
    for task in tasks:
        rows = store.conn.execute("SELECT actor FROM executions WHERE task_id=? AND kind IN ('IMPLEMENTATION','REVIEW')", (task,))
        actors.update(_actor(row["actor"]) for row in rows)
        rows = store.conn.execute("SELECT produced_by FROM candidates WHERE task_id=?", (task,))
        actors.update(_actor(row["produced_by"]) for row in rows)
        rows = store.conn.execute("SELECT payload FROM evidence WHERE task_id=? AND kind='REVIEW'", (task,))
        for row in rows:
            actors.update(_review_actors(_decode(row["payload"])))
    return actors


def _workload_digest(store: Store, project: Path, task: str) -> str | None:
    report = preflight_workload(project, store)
    problem = frozen_workload_selection_problem(project, store, task, report=report)
    if problem is not None:
        code = "workload_selection_missing" if ":selection_missing:" in problem else "workload_selection_changed"
        raise WorkloadPreflightError(code, problem)
    if not report.get("configured"):
        return None
    selection = workload_identity(report, task)
    if selection is None:
        raise ObjectiveAttachmentError("objective_workload_identity_missing")
    return _digest({"task_id": task, **selection})


def _current_bindings(store: Store, project: Path, task: str, objective: str) -> JsonObject:
    if Path(store.db_path).resolve().parent != project.resolve() / ".stagemesh":
        raise ObjectiveAttachmentError("objective_store_project_mismatch")
    config = load_config(project)
    authority = config.approval_authority
    if authority is None:
        raise ObjectiveAttachmentError("objective_accountable_authority_missing")
    decision = check_accountable_approval(store, project, task, BOUNDARY_PICKUP, required_roles=(), record_refusal=False)
    if decision is None or not decision.allowed or not decision.receipt_id:
        raise ObjectiveAttachmentError("objective_accountable_approval_missing")
    plan, challenge = _plan_and_challenge(store, project, objective)
    _terminal(plan, task)
    actors = _actors(store, tuple(item.id for item in plan.plan.tasks))
    actors.update((challenge.challenge.planner_identity.casefold(), challenge.challenge.challenger_identity.casefold()))
    if authority.approver_id.casefold() in actors:
        raise ObjectiveAttachmentError("objective_approver_role_conflict")
    contract, baseline = store.task_contract(task), store.task_baseline(task)
    if contract is None or baseline is None:
        raise ObjectiveAttachmentError("objective_task_identity_missing")
    if not config.github.owner or not config.github.repo:
        raise ObjectiveAttachmentError("objective_repository_missing")
    return {"version": 2, "repository": f"{config.github.owner}/{config.github.repo}".casefold(), "task_id": task,
            "objective_id": objective, "plan_digest": plan.digest, "plan_revision": plan.plan.revision,
            "terminal_task_id": task, "contract_digest": str(contract["digest"]), "baseline_sha": str(baseline),
            "authority_digest": authority.digest, "approver_id": authority.approver_id,
            "workload_selection_digest": _workload_digest(store, project, task)}


def current_attachment(store: Store, project: Path, task: str) -> JsonObject | None:
    """Return a complete current attachment; no record is the sole legacy case."""
    chain = _read_chain(store, project, task)
    if not chain:
        return None
    leaf = _projection(chain[-1])
    expected = _current_bindings(store, project, task, str(leaf["objective_id"]))
    if any(_canonical(leaf[key]) != _canonical(value) for key, value in expected.items()):
        raise ObjectiveAttachmentError("objective_attachment_stale")
    return leaf


def _new_receipt(bindings: JsonObject, previous: JsonObject | None) -> JsonObject:
    payload = {**bindings, "previous_attachment_digest": None if previous is None else previous["attachment_digest"],
               "previous_receipt_digest": None if previous is None else previous["receipt_digest"],
               "receipt_id": uuid.uuid4().hex}
    payload["attachment_digest"] = _attachment_digest(payload)
    payload.update(event="objective_attachment_recorded", recorded_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    payload["receipt_digest"] = _digest(payload)
    _validate(payload, receipt=True)
    return payload


def _write_projection(project: Path, task: str, receipt: JsonObject) -> None:
    directory = _directory(project, task)
    directory.mkdir(parents=True, exist_ok=True)
    _require_safe_path(project, directory)
    path = directory / (str(receipt["attachment_digest"]) + ".json")
    text = _canonical(_projection(receipt)) + "\n"
    if path.exists():
        _require_safe_path(project, path)
        if path.read_text(encoding="utf-8") != text:
            raise ObjectiveAttachmentError("objective_attachment_projection_conflict")
        return
    pending = project / ".stagemesh" / ("objective-attachment-" + str(receipt["receipt_id"]) + ".tmp")
    _require_safe_path(project, pending)
    if pending.exists():
        if not pending.is_file() or not text.startswith(pending.read_text(encoding="utf-8")):
            raise ObjectiveAttachmentError("objective_attachment_pending_conflict")
        pending.unlink()  # exact receipt owns this incomplete projection; no authority is removed
    try:
        with pending.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _require_safe_path(project, path)
        os.replace(pending, path)
    finally:
        if pending.exists():
            pending.unlink()


def _attach_owned(store: Store, project: Path, task: str, objective: str, predecessor: str | None) -> JsonObject:
    if store.has_active_claim(task) or store.active_execution_kinds(task):
        raise ObjectiveAttachmentError("objective_task_execution_active")
    bindings = _current_bindings(store, project, task, objective)
    chain = _read_chain(store, project, task, recover_leaf=True)
    previous = chain[-1] if chain else None
    if previous is not None:
        if any(previous[key] != bindings[key] for key in ("repository", "task_id", "objective_id", "terminal_task_id", "workload_selection_digest")):
            raise ObjectiveAttachmentError("objective_attachment_authority_repointed")
        if all(_canonical(previous[key]) == _canonical(value) for key, value in bindings.items()):
            leaf_missing = not (_directory(project, task) / (str(previous["attachment_digest"]) + ".json")).exists()
            recovering_original_cas = leaf_missing and predecessor == previous["previous_attachment_digest"]
            if predecessor not in (None, previous["attachment_digest"]) and not recovering_original_cas:
                raise ObjectiveAttachmentError("objective_attachment_predecessor_changed")
            _write_projection(project, task, previous)
            return _projection(previous)
        if predecessor != previous["attachment_digest"]:
            raise ObjectiveAttachmentError("objective_attachment_predecessor_required")
        _read_chain(store, project, task)  # supersession cannot cover an incomplete predecessor
    elif predecessor is not None:
        raise ObjectiveAttachmentError("objective_attachment_predecessor_missing")
    if len(chain) >= MAX_ATTACHMENTS:
        raise ObjectiveAttachmentError("objective_attachment_history_exhausted")
    receipt = _new_receipt(bindings, previous)
    record_audit(store, ATTACHMENT_EVENT, receipt)
    _write_projection(project, task, receipt)
    return _projection(receipt)


def attach_objective(store: Store, project: Path, task: str, objective: str, *, expected_attachment: str | None = None) -> JsonObject:
    """Operator-only attachment with all protected values derived internally."""
    if os.environ.get(PROVIDER_PROCESS_ENV):
        raise ObjectiveAttachmentError("objective_operator_boundary_required")
    _identifier(task)
    _identifier(objective)
    if expected_attachment is not None and not _hex(expected_attachment):
        raise ObjectiveAttachmentError("objective_attachment_predecessor_invalid")
    database = connected_dispatch_database(store.conn)
    if database is None:
        raise ObjectiveAttachmentError("objective_durable_store_required")
    project = Path(project).resolve()
    try:
        with stage_dispatch_lock(database, task).hold(f"attach-objective:{task}"):
            return _attach_owned(store, project, task, objective, expected_attachment)
    except IntegrationLockTimeout as exc:
        raise ObjectiveAttachmentError("objective_task_dispatch_busy") from exc
