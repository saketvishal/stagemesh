"""Code-owned review-role context across the existing fallback adapter.

The adapter records process cleanup; Reviewer records whether the returned work
is a valid stage result. Neither provider prose nor argv selects a logical role.
"""
from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from dataclasses import replace
import json
import time
import uuid
from pathlib import Path

from .domain import ExecutionStatus
from .persistence import Store
from .provider_operations import (
    DispatchIntent, JsonObject, OperationRefusal, cancel_unstarted,
    OperationInputs, current_review_inputs, finish_attempt, reserve_attempt,
)
from .review_identity import require_independent_implementation_lineage


@dataclass
class ReviewDispatch:
    store: Store
    project: Path
    task: str
    candidate: str
    role: str
    pending: DispatchIntent | None = None
    cleanup_confirmed: bool = False
    lifecycle_execution_id: str | None = None
    refresh_model_identity: bool = False


_current: ContextVar[ReviewDispatch | None] = ContextVar('review_dispatch_operation', default=None)


def bind_review_owner(execution_id: str) -> None:
    scope = _current.get()
    if scope is not None:
        scope.lifecycle_execution_id = execution_id


def is_current_review_owner(store: Store, execution_id: str) -> bool:
    scope = _current.get()
    return scope is not None and scope.store is store and scope.lifecycle_execution_id == execution_id


def review_context(store: Store | None, project: Path, task: str | None, candidate: str) -> tuple[Store | None, str | None]:
    """Wrappers cannot discard the lifecycle's protected store or task identity."""
    scope = _current.get()
    if scope is None:
        return store, task
    if (scope.project != project.resolve() or scope.candidate != candidate
            or (store is not None and store is not scope.store)
            or (task is not None and task != scope.task)):
        raise OperationRefusal('operation_review_context_mismatch')
    return scope.store, scope.task


def enter_review(
    store: Store,
    project: Path,
    task: str,
    candidate: str,
    role: str | None,
    *,
    refresh_model_identity: bool = False,
) -> Token[ReviewDispatch | None]:
    if role not in {None, 'normal', 'adverse'}:
        raise OperationRefusal('operation_role_invalid')
    scope = ReviewDispatch(
        store,
        project.resolve(),
        task,
        candidate,
        'REVIEW_ADVERSE' if role == 'adverse' else 'REVIEW_NORMAL',
        refresh_model_identity=bool(refresh_model_identity and role != 'adverse'),
    )
    return _current.set(scope)


def review_model_refresh_requested() -> bool:
    scope = _current.get()
    return bool(scope is not None and scope.refresh_model_identity)


def leave_review(token: Token[ReviewDispatch | None]) -> None:
    try:
        scope = _current.get()
        if scope is not None and scope.pending is not None:
            finish_attempt(scope.store, scope.pending, ExecutionStatus.UNKNOWN, result='review_outcome_unconfirmed')
    finally:
        _current.reset(token)


def reserve_review(store: Store, project: Path, task: str, candidate: str, command: JsonObject, *, adapter: object | None = None, launch_cwd: Path | None = None) -> DispatchIntent | None:
    scope = _current.get()
    role = scope.role if scope is not None else 'REVIEW_NORMAL'
    inputs = current_review_inputs(store, project, task, candidate, role)
    if inputs is None:
        return None
    if scope is None or (scope.store is not store or scope.project != project.resolve() or scope.task != task or scope.candidate != candidate):
        raise OperationRefusal('operation_review_context_missing')
    if scope.pending is not None:
        raise OperationRefusal('operation_unknown')
    require_review_dispatch_independence(store, project, task, candidate, command, adapter=adapter, launch_cwd=launch_cwd)
    scope.pending = reserve_attempt(store, inputs, claim_id=None, command=command)
    scope.cleanup_confirmed = False
    return scope.pending


def require_review_dispatch_independence(
    store: Store, project: Path, task: str, candidate: str, command: JsonObject,
    *, adapter: object | None, launch_cwd: Path | None,
) -> None:
    """Check retained identity and exact readiness without reserving or invoking a provider."""
    from .config import load_config
    from .provider_acceptance import require_dispatch_readiness

    require_independent_implementation_lineage(store, task, candidate, command)
    ttl = load_config(project).live_acceptance_ttl_seconds
    proof = require_dispatch_readiness(store, str(command['provider']), "review", adapter=adapter, ttl_seconds=ttl, launch_cwd=launch_cwd)
    require_independent_implementation_lineage(store, task, candidate, command,
        executable=proof.get("executable"), launch_executable=proof.get("launch_executable"),
        linux_script_interpreter=proof.get("linux_script_interpreter"), require_executable=True)


def note_review_cleanup() -> None:
    scope = _current.get()
    if scope is not None:
        scope.cleanup_confirmed = True


def cancel_review_start(result: str) -> None:
    scope = _current.get()
    if scope is not None and scope.pending is not None:
        cancel_unstarted(scope.store, scope.pending, result=result)
        scope.pending = None


def finish_review(*, success: bool, reason: str | None = None, publish: Callable[[], None] | None = None) -> None:
    scope = _current.get()
    if scope is None or scope.pending is None:
        if publish is not None:
            publish()
        return
    status = ExecutionStatus.SUCCEEDED if success else ExecutionStatus.FAILED
    if not scope.cleanup_confirmed:
        status = ExecutionStatus.UNKNOWN
    finish_attempt(scope.store, scope.pending, status, result=reason if status != ExecutionStatus.UNKNOWN else 'review_cleanup_unconfirmed', publish=publish)
    scope.pending = None


REPAIR_EVENT = 'provider.review_repair_authorized'
MODEL_REFRESH_REASON = 'REVIEW_MODEL_IDENTITY_REFRESH'
_REPAIR_FIELDS = {'version', 'reason', 'task_id', 'role', 'predecessor_operation',
    'old_inputs_digest', 'new_inputs_digest', 'authority_digest', 'implementation_intent',
    'implementation_terminal', 'implementation_authorization', 'allowance_digest', 'receipt_digest'}
_MODEL_REFRESH_FIELDS = {'version', 'reason', 'task_id', 'role', 'candidate_sha', 'predecessor_operation',
    'predecessor_intent', 'predecessor_terminal', 'old_inputs_digest', 'new_inputs_digest',
    'authority_digest', 'receipt_digest'}


def review_authorizations(store: Store) -> list[JsonObject]:
    """Review reuses the consumed implementation repair or a single-use model-identity refresh."""
    from . import provider_operations as ledger
    implementation = ledger._authorizations(store)
    records: list[JsonObject] = []
    consumed: set[tuple[str, ...]] = set()
    for row in store.conn.execute('SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid', (REPAIR_EVENT,)):
        value = json.loads(row[0], object_pairs_hook=ledger._unique)
        if isinstance(value, dict) and value.get('reason') == MODEL_REFRESH_REASON:
            _validate_model_refresh_receipt(value)
            key: tuple[str, ...] = ('model_refresh', str(value['predecessor_intent']), str(value['role']))
        else:
            _validate_review_receipt(value, implementation)
            key = (str(value['implementation_intent']), str(value['role']))
        if key in consumed:
            raise OperationRefusal('operation_authorization_conflict')
        consumed.add(key)
        records.append(value)
    return records


def _validate_model_refresh_receipt(value: object) -> None:
    from . import provider_operations as ledger
    if not isinstance(value, dict) or set(value) != _MODEL_REFRESH_FIELDS:
        raise OperationRefusal('operation_authorization_invalid')
    if type(value['version']) is not int or value['version'] != 1 or value['reason'] != MODEL_REFRESH_REASON:
        raise OperationRefusal('operation_authorization_invalid')
    if value['role'] != 'REVIEW_NORMAL' or not ledger._text(value['task_id']) or not ledger._text(value['candidate_sha']):
        raise OperationRefusal('operation_authorization_invalid')
    hex_fields = _MODEL_REFRESH_FIELDS - {'version', 'reason', 'task_id', 'role', 'candidate_sha'}
    if any(not ledger._hex(value[key]) for key in hex_fields):
        raise OperationRefusal('operation_authorization_invalid')
    if value['receipt_digest'] != ledger._digest({key: val for key, val in value.items() if key != 'receipt_digest'}):
        raise OperationRefusal('operation_authorization_invalid')


def _normal_role_has_model_identity(normal_role: object) -> bool:
    if not isinstance(normal_role, dict):
        return False
    from .review import _valid_role_model_policy
    eff = normal_role.get('verified_effective_model')
    provider = str(normal_role.get('provider') or '')
    return (
        isinstance(eff, str)
        and bool(eff.strip())
        and _valid_role_model_policy(normal_role.get('model_policy'), provider) is not None
    )


def _normal_review_evidence_flags(store: Store, task_id: str, candidate_sha: str, contract_digest: str) -> tuple[bool, bool]:
    """Return (has_unmodeled_passing_normal, has_modeled_passing_normal) from bound REVIEW evidence."""
    from .domain import EvidenceKind
    has_unmodeled = False
    has_modeled = False
    for payload in store.bound_evidence_payloads(task_id, candidate_sha, EvidenceKind.REVIEW, contract_digest):
        if payload.get('review_role') != 'normal':
            continue
        roles = payload.get('review_roles')
        normal = roles.get('normal') if isinstance(roles, dict) else None
        if not isinstance(normal, dict) or normal.get('verdict') != 'PASS':
            continue
        if _normal_role_has_model_identity(normal):
            has_modeled = True
        else:
            has_unmodeled = True
    return has_unmodeled, has_modeled


def _review_model_refresh_receipt(
    store: Store, inputs: OperationInputs, previous: JsonObject, records: list[JsonObject], *, require_no_modeled: bool = False,
) -> JsonObject:
    from . import provider_operations as ledger
    old = ledger._input(previous['inputs'])
    if (
        old.role != 'REVIEW_NORMAL'
        or inputs.role != 'REVIEW_NORMAL'
        or ledger._raw_inputs(old) != ledger._raw_inputs(inputs)
    ):
        raise OperationRefusal('operation_input_authorization_required')
    _known_review_predecessor(previous, records)
    outcomes = [r for r in records if r['event'] == 'terminal' and r['intent_digest'] == previous['digest']]
    if len(outcomes) != 1 or outcomes[0]['status'] != 'SUCCEEDED' or outcomes[0]['candidate_sha'] != inputs.candidate_sha:
        raise OperationRefusal('operation_input_authorization_required')
    # Never chain a model-identity refresh off a prior model-identity refresh.
    prior_refresh_digests = {
        str(r['receipt_digest']) for r in review_authorizations(store) if r.get('reason') == MODEL_REFRESH_REASON
    }
    if old.authorization_digest in prior_refresh_digests:
        raise OperationRefusal('operation_input_authorization_required')
    candidates = store.conn.execute(
        'SELECT durable_handoff FROM candidates WHERE task_id=? AND sha=?',
        (inputs.task_id, inputs.candidate_sha),
    ).fetchall()
    if len(candidates) != 1 or candidates[0][0] != 1:
        raise OperationRefusal('operation_candidate_unproven')
    has_unmodeled, has_modeled = _normal_review_evidence_flags(
        store, inputs.task_id, inputs.candidate_sha, inputs.contract_digest
    )
    if not has_unmodeled or (require_no_modeled and has_modeled):
        raise OperationRefusal('operation_input_authorization_required')
    value: JsonObject = dict(
        version=1,
        reason=MODEL_REFRESH_REASON,
        task_id=inputs.task_id,
        role=inputs.role,
        candidate_sha=inputs.candidate_sha,
        predecessor_operation=previous['operation_digest'],
        predecessor_intent=previous['digest'],
        predecessor_terminal=outcomes[0]['digest'],
        old_inputs_digest=ledger._digest(previous['inputs']),
        new_inputs_digest=ledger._digest(ledger._raw_inputs(inputs)),
        authority_digest=ledger._repair_authority(inputs),
    )
    value['receipt_digest'] = ledger._digest(value)
    return value


def authorize_review_model_refresh(
    store: Store, inputs: OperationInputs, previous: JsonObject, records: list[JsonObject]
) -> OperationInputs:
    value = _review_model_refresh_receipt(store, inputs, previous, records, require_no_modeled=True)
    existing = [
        r for r in review_authorizations(store)
        if r.get('reason') == MODEL_REFRESH_REASON
        and (r['predecessor_intent'], r['role']) == (value['predecessor_intent'], value['role'])
    ]
    if existing and existing != [value]:
        raise OperationRefusal('operation_authorization_conflict')
    if not existing:
        store.conn.execute(
            'INSERT INTO audit_events VALUES (?,?,?,?)',
            (str(uuid.uuid4()), REPAIR_EVENT, json.dumps(value, sort_keys=True), time.time()),
        )
    return replace(inputs, authorization_digest=str(value['receipt_digest']))


def _validate_review_receipt(value: object, implementation: list[JsonObject]) -> None:
    from . import provider_operations as ledger
    if not isinstance(value, dict) or set(value) != _REPAIR_FIELDS:
        raise OperationRefusal('operation_authorization_invalid')
    if type(value['version']) is not int or value['version'] != 1 or value['reason'] != 'REVIEW_CANDIDATE_REPAIR':
        raise OperationRefusal('operation_authorization_invalid')
    if value['role'] not in {'REVIEW_NORMAL', 'REVIEW_ADVERSE'} or not ledger._text(value['task_id']):
        raise OperationRefusal('operation_authorization_invalid')
    if any(not ledger._hex(value[key]) for key in _REPAIR_FIELDS - {'version', 'reason', 'task_id', 'role'}):
        raise OperationRefusal('operation_authorization_invalid')
    if value['receipt_digest'] != ledger._digest({key: val for key, val in value.items() if key != 'receipt_digest'}):
        raise OperationRefusal('operation_authorization_invalid')
    parents = [r for r in implementation if r['receipt_digest'] == value['implementation_authorization']]
    if len(parents) != 1 or parents[0]['task_id'] != value['task_id'] or ledger._digest(parents[0]['allowance']) != value['allowance_digest']:
        raise OperationRefusal('operation_allowance_invalid')


def _review_repair_receipt(store: Store, inputs: OperationInputs, previous: JsonObject, records: list[JsonObject]) -> JsonObject:
    from . import provider_operations as ledger
    old = ledger._input(previous['inputs'])
    if (old.role != inputs.role or old.candidate_sha == inputs.candidate_sha
            or replace(old, candidate_sha=inputs.candidate_sha, authorization_digest=None) != replace(inputs, authorization_digest=None)):
        raise OperationRefusal('operation_input_authorization_required')
    _known_review_predecessor(previous, records)
    implementation, terminal = _successful_repair(inputs, old, records)
    parent = ledger._input(implementation['inputs'])
    authorizations = [r for r in ledger._authorizations(store) if r['receipt_digest'] == parent.authorization_digest]
    if len(authorizations) != 1:
        raise OperationRefusal('operation_input_authorization_required')
    candidates = store.conn.execute('SELECT durable_handoff FROM candidates WHERE task_id=? AND sha=?', (inputs.task_id, inputs.candidate_sha)).fetchall()
    if len(candidates) != 1 or candidates[0][0] != 1:
        raise OperationRefusal('operation_candidate_unproven')
    value: JsonObject = dict(version=1, reason='REVIEW_CANDIDATE_REPAIR', task_id=inputs.task_id, role=inputs.role,
        predecessor_operation=previous['operation_digest'], old_inputs_digest=ledger._digest(previous['inputs']),
        new_inputs_digest=ledger._digest(ledger._raw_inputs(inputs)), authority_digest=ledger._repair_authority(inputs),
        implementation_intent=implementation['digest'], implementation_terminal=terminal['digest'],
        implementation_authorization=parent.authorization_digest, allowance_digest=ledger._digest(authorizations[0]['allowance']))
    value['receipt_digest'] = ledger._digest(value)
    return value


def _known_review_predecessor(previous: JsonObject, records: list[JsonObject]) -> None:
    from . import provider_operations as ledger
    terminal = [r for r in records if r['event'] == 'terminal' and r['intent_digest'] == previous['digest']]
    if (len(terminal) != 1 or terminal[0]['status'] not in {'SUCCEEDED', 'FAILED', 'NOT_STARTED'}
            or terminal[0]['candidate_sha'] != ledger._input(previous['inputs']).candidate_sha):
        raise OperationRefusal('operation_input_authorization_required')
    for intent in records:
        if intent['event'] != 'intent' or intent['task_id'] != previous['task_id']:
            continue
        outcomes = [r for r in records if r['event'] == 'terminal' and r['intent_digest'] == intent['digest']]
        if len(outcomes) != 1 or outcomes[0]['status'] == 'UNKNOWN':
            raise OperationRefusal('operation_input_authorization_required')


def _successful_repair(inputs: OperationInputs, old: OperationInputs, records: list[JsonObject]) -> tuple[JsonObject, JsonObject]:
    from . import provider_operations as ledger
    implementations = [r for r in records if r['event'] == 'intent' and r['task_id'] == inputs.task_id and ledger._input(r['inputs']).role == 'IMPLEMENT']
    if not implementations:
        raise OperationRefusal('operation_input_authorization_required')
    latest = implementations[-1]
    parent = ledger._input(latest['inputs'])
    if (parent.authorization_digest is None
            or ledger._raw_inputs(parent) != ledger._raw_inputs(replace(inputs, role='IMPLEMENT', candidate_sha=old.candidate_sha))):
        raise OperationRefusal('operation_input_authorization_required')
    outcomes = [r for r in records if r['event'] == 'terminal' and r['intent_digest'] == latest['digest']]
    if len(outcomes) != 1 or outcomes[0]['status'] != 'SUCCEEDED' or outcomes[0]['candidate_sha'] != inputs.candidate_sha:
        raise OperationRefusal('operation_input_authorization_required')
    return latest, outcomes[0]


def authorize_review_repair(store: Store, inputs: OperationInputs, previous: JsonObject, records: list[JsonObject]) -> OperationInputs:
    value = _review_repair_receipt(store, inputs, previous, records)
    existing = [r for r in review_authorizations(store) if (r['implementation_intent'], r['role']) == (value['implementation_intent'], value['role'])]
    if existing and existing != [value]:
        raise OperationRefusal('operation_authorization_conflict')
    if not existing:
        store.conn.execute('INSERT INTO audit_events VALUES (?,?,?,?)',
                           (str(uuid.uuid4()), REPAIR_EVENT, json.dumps(value, sort_keys=True), time.time()))
    return replace(inputs, authorization_digest=str(value['receipt_digest']))


def validate_review_transition(store: Store, value: JsonObject, records: list[JsonObject]) -> None:
    from . import provider_operations as ledger
    current = ledger._input(value['inputs'])
    receipts = [r for r in review_authorizations(store) if r['receipt_digest'] == current.authorization_digest]
    previous = [r for r in records if r['event'] == 'intent' and ledger._input(r['inputs']).scope == current.scope and r['operation_digest'] != value['operation_digest']]
    # A retry validates against the prefix before its first authorized dispatch.
    prefix = []
    for record in records:
        if record['event'] == 'intent' and record['operation_digest'] == value['operation_digest']:
            break
        prefix.append(record)
    if len(receipts) != 1 or not previous:
        raise OperationRefusal('operation_authorization_invalid')
    expected = (
        _review_model_refresh_receipt(store, current, previous[-1], prefix)
        if receipts[0].get('reason') == MODEL_REFRESH_REASON
        else _review_repair_receipt(store, current, previous[-1], prefix)
    )
    if receipts[0] != expected:
        raise OperationRefusal('operation_authorization_invalid')
