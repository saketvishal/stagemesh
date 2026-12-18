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
    if scope.refresh_model_identity:
        req_fn = getattr(adapter, 'requested_model_for', None)
        if not callable(req_fn) or not req_fn('review'):
            raise OperationRefusal('operation_input_authorization_required')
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
REBASED_REVIEW_REASON = 'REVIEW_CANDIDATE_REBASED'
_REPAIR_FIELDS = {'version', 'reason', 'task_id', 'role', 'predecessor_operation',
    'old_inputs_digest', 'new_inputs_digest', 'authority_digest', 'implementation_intent',
    'implementation_terminal', 'implementation_authorization', 'allowance_digest', 'receipt_digest'}
_MODEL_REFRESH_FIELDS = {'version', 'reason', 'task_id', 'role', 'candidate_sha', 'predecessor_operation',
    'predecessor_intent', 'predecessor_terminal', 'predecessor_evidence_id',
    'old_inputs_digest', 'new_inputs_digest', 'authority_digest', 'receipt_digest'}
_REBASED_REVIEW_FIELDS = {'version', 'reason', 'task_id', 'role', 'from_candidate', 'candidate_sha',
    'onto', 'rebased_event_id', 'predecessor_operation', 'predecessor_intent',
    'old_inputs_digest', 'new_inputs_digest', 'authority_digest', 'receipt_digest'}


def review_authorizations(store: Store) -> list[JsonObject]:
    """Review reuses the consumed implementation repair, a rebase derivation, or a single-use model-identity refresh."""
    from . import provider_operations as ledger
    implementation = ledger._authorizations(store)
    records: list[JsonObject] = []
    consumed: set[tuple[str, ...]] = set()
    for row in store.conn.execute('SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid', (REPAIR_EVENT,)):
        value = json.loads(row[0], object_pairs_hook=ledger._unique)
        if isinstance(value, dict) and value.get('reason') == MODEL_REFRESH_REASON:
            _validate_model_refresh_receipt(value)
            key: tuple[str, ...] = ('model_refresh', str(value['predecessor_intent']), str(value['role']))
        elif isinstance(value, dict) and value.get('reason') == REBASED_REVIEW_REASON:
            _validate_rebased_review_receipt(value)
            key = ('candidate_rebased', str(value['rebased_event_id']), str(value['role']))
        else:
            _validate_review_receipt(value, implementation)
            key = (str(value['implementation_intent']), str(value['role']))
        if key in consumed:
            raise OperationRefusal('operation_authorization_conflict')
        consumed.add(key)
        records.append(value)
    return records


def _validate_rebased_review_receipt(value: object) -> None:
    from . import provider_operations as ledger
    if not isinstance(value, dict) or set(value) != _REBASED_REVIEW_FIELDS:
        raise OperationRefusal('operation_authorization_invalid')
    if type(value['version']) is not int or value['version'] != 1 or value['reason'] != REBASED_REVIEW_REASON:
        raise OperationRefusal('operation_authorization_invalid')
    if (
        value['role'] not in {'REVIEW_NORMAL', 'REVIEW_ADVERSE'}
        or not ledger._text(value['task_id'])
        or not ledger._text(value['from_candidate'])
        or not ledger._text(value['candidate_sha'])
        or not ledger._text(value['onto'])
        or not ledger._text(value['rebased_event_id'])
        or value['from_candidate'] == value['candidate_sha']
    ):
        raise OperationRefusal('operation_authorization_invalid')
    hex_fields = _REBASED_REVIEW_FIELDS - {'version', 'reason', 'task_id', 'role', 'from_candidate', 'candidate_sha', 'onto', 'rebased_event_id'}
    if any(not ledger._hex(value[key]) for key in hex_fields):
        raise OperationRefusal('operation_authorization_invalid')
    if value['receipt_digest'] != ledger._digest({key: val for key, val in value.items() if key != 'receipt_digest'}):
        raise OperationRefusal('operation_authorization_invalid')


def _validate_model_refresh_receipt(value: object) -> None:
    from . import provider_operations as ledger
    if not isinstance(value, dict) or set(value) != _MODEL_REFRESH_FIELDS:
        raise OperationRefusal('operation_authorization_invalid')
    if type(value['version']) is not int or value['version'] != 1 or value['reason'] != MODEL_REFRESH_REASON:
        raise OperationRefusal('operation_authorization_invalid')
    if (
        value['role'] != 'REVIEW_NORMAL'
        or not ledger._text(value['task_id'])
        or not ledger._text(value['candidate_sha'])
        or not ledger._text(value['predecessor_evidence_id'])
    ):
        raise OperationRefusal('operation_authorization_invalid')
    hex_fields = _MODEL_REFRESH_FIELDS - {'version', 'reason', 'task_id', 'role', 'candidate_sha', 'predecessor_evidence_id'}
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


def _matching_unmodeled_normal_evidence(
    store: Store,
    task_id: str,
    candidate_sha: str,
    contract_digest: str,
    previous_command: object,
    *,
    before_time: float | None = None,
    expected_id: str | None = None,
) -> str:
    """Return the evidence ID of the passing unmodeled NORMAL receipt matching `previous_command`
    strictly at or before `before_time`, failing closed if a modeled NORMAL receipt already existed."""
    if not isinstance(previous_command, dict):
        raise OperationRefusal('operation_input_authorization_required')
    prev_provider = str(previous_command.get('provider') or '')
    prev_digest = str(previous_command.get('command_digest') or '')
    if not prev_provider or not prev_digest:
        raise OperationRefusal('operation_input_authorization_required')
    rows = store.conn.execute(
        "SELECT id, payload, created_at FROM evidence "
        "WHERE task_id=? AND candidate_sha=? AND kind='REVIEW' AND status='PASSED' ORDER BY rowid ASC",
        (task_id, candidate_sha),
    ).fetchall()
    matched_id: str | None = None
    for row in rows:
        ev_id = str(row['id'])
        created_at = float(row['created_at'])
        if before_time is not None and created_at > before_time:
            continue
        payload = json.loads(row['payload'])
        if not isinstance(payload, dict) or payload.get('contract_hash') != contract_digest:
            continue
        if payload.get('review_role') != 'normal':
            continue
        roles = payload.get('review_roles')
        normal = roles.get('normal') if isinstance(roles, dict) else None
        if not isinstance(normal, dict) or normal.get('verdict') != 'PASS':
            continue
        if _normal_role_has_model_identity(normal):
            raise OperationRefusal('operation_input_authorization_required')
        if (
            str(normal.get('provider') or '').casefold() == prev_provider.casefold()
            and str(normal.get('command_digest') or '') == prev_digest
        ):
            if expected_id is None or ev_id == expected_id:
                matched_id = ev_id
    if matched_id is None:
        raise OperationRefusal('operation_input_authorization_required')
    return matched_id


def _review_model_refresh_receipt(
    store: Store,
    inputs: OperationInputs,
    previous: JsonObject,
    records: list[JsonObject],
    *,
    command: object,
    before_time: float | None = None,
    expected_evidence_id: str | None = None,
) -> JsonObject:
    from . import provider_operations as ledger
    old = ledger._input(previous['inputs'])
    if (
        old.role != 'REVIEW_NORMAL'
        or inputs.role != 'REVIEW_NORMAL'
        or ledger._raw_inputs(old) != ledger._raw_inputs(inputs)
    ):
        raise OperationRefusal('operation_input_authorization_required')
    prev_cmd = previous.get('command')
    cmd_aliases = set(command.get('alias_digests') or ()) if isinstance(command, dict) else set()
    prev_aliases = set(prev_cmd.get('alias_digests') or ()) if isinstance(prev_cmd, dict) else set()
    if (
        not isinstance(command, dict)
        or not isinstance(prev_cmd, dict)
        or not ledger._text(command.get('command_digest'))
        or not cmd_aliases
        or bool(cmd_aliases & prev_aliases)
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
    evidence_id = _matching_unmodeled_normal_evidence(
        store,
        inputs.task_id,
        inputs.candidate_sha,
        inputs.contract_digest,
        previous.get('command'),
        before_time=before_time,
        expected_id=expected_evidence_id,
    )
    value: JsonObject = dict(
        version=1,
        reason=MODEL_REFRESH_REASON,
        task_id=inputs.task_id,
        role=inputs.role,
        candidate_sha=inputs.candidate_sha,
        predecessor_operation=previous['operation_digest'],
        predecessor_intent=previous['digest'],
        predecessor_terminal=outcomes[0]['digest'],
        predecessor_evidence_id=evidence_id,
        old_inputs_digest=ledger._digest(previous['inputs']),
        new_inputs_digest=ledger._digest(ledger._raw_inputs(inputs)),
        authority_digest=ledger._repair_authority(inputs),
    )
    value['receipt_digest'] = ledger._digest(value)
    return value


def authorize_review_model_refresh(
    store: Store, inputs: OperationInputs, previous: JsonObject, records: list[JsonObject], *, command: object,
) -> OperationInputs:
    scope = _current.get()
    if scope is None or not scope.refresh_model_identity:
        raise OperationRefusal('operation_input_authorization_required')
    from .config import load_config
    if not load_config(scope.project, detect_remote=False).allow_same_provider_model_independence:
        raise OperationRefusal('operation_input_authorization_required')
    now = time.time()
    value = _review_model_refresh_receipt(store, inputs, previous, records, command=command, before_time=now)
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
            (str(uuid.uuid4()), REPAIR_EVENT, json.dumps(value, sort_keys=True), now),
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


def _audited_rebase_chain(
    store: Store,
    task_id: str,
    from_candidate: str,
    to_candidate: str,
    *,
    before_time: float | None = None,
    max_rowid: int | None = None,
) -> tuple[str, str]:
    """Return (latest_rebased_event_id, latest_onto) if `to_candidate` is derived from `from_candidate`
    by an unambiguous audited integration.rebased + candidate.implementation_identity_derived(kind=rebase) chain
    recorded at or before `before_time` (and strictly before `max_rowid` during replay)."""
    rebased_edges: dict[str, list[tuple[str, str, str]]] = {}
    derived_pairs: set[tuple[str, str]] = set()
    for row in store.conn.execute(
        "SELECT rowid, id, event_type, payload, created_at FROM audit_events "
        "WHERE event_type IN ('integration.rebased', 'candidate.implementation_identity_derived') ORDER BY rowid ASC"
    ):
        if max_rowid is not None and int(row['rowid']) >= max_rowid:
            continue
        if before_time is not None and float(row['created_at']) > before_time:
            continue
        try:
            payload = json.loads(row['payload'])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or str(payload.get('task_id') or '') != task_id:
            continue
        to_sha = payload.get('candidate_sha')
        src_sha = payload.get('from_candidate')
        if not isinstance(to_sha, str) or not to_sha or not isinstance(src_sha, str) or not src_sha or to_sha == src_sha:
            continue
        if row['event_type'] == 'candidate.implementation_identity_derived':
            if payload.get('kind') == 'rebase':
                derived_pairs.add((to_sha, src_sha))
        else:
            onto = payload.get('onto')
            if isinstance(onto, str) and onto:
                rebased_edges.setdefault(to_sha, []).append((str(row['id']), src_sha, onto))
    cur = to_candidate
    seen: set[str] = {cur}
    latest_event_id: str | None = None
    latest_onto: str | None = None
    for _ in range(32):
        edges = rebased_edges.get(cur)
        if not edges or len(edges) != 1:
            raise OperationRefusal('operation_input_authorization_required')
        ev_id, src_sha, onto = edges[0]
        if (cur, src_sha) not in derived_pairs or src_sha in seen:
            raise OperationRefusal('operation_input_authorization_required')
        if latest_event_id is None:
            latest_event_id, latest_onto = ev_id, onto
        if src_sha == from_candidate:
            return latest_event_id, latest_onto or onto
        seen.add(src_sha)
        cur = src_sha
    raise OperationRefusal('operation_input_authorization_required')


def _review_rebased_receipt(
    store: Store,
    inputs: OperationInputs,
    previous: JsonObject,
    records: list[JsonObject],
    *,
    before_time: float | None = None,
    max_rowid: int | None = None,
) -> JsonObject:
    from . import provider_operations as ledger
    old = ledger._input(previous['inputs'])
    if (
        old.role != inputs.role
        or old.candidate_sha == inputs.candidate_sha
        or not old.candidate_sha
        or not inputs.candidate_sha
        or replace(old, candidate_sha=inputs.candidate_sha, authorization_digest=None) != replace(inputs, authorization_digest=None)
    ):
        raise OperationRefusal('operation_input_authorization_required')
    _known_review_predecessor(previous, records)
    rebased_event_id, onto = _audited_rebase_chain(
        store, inputs.task_id, old.candidate_sha, inputs.candidate_sha, before_time=before_time, max_rowid=max_rowid,
    )
    candidates = store.conn.execute(
        'SELECT durable_handoff FROM candidates WHERE task_id=? AND sha=?',
        (inputs.task_id, inputs.candidate_sha),
    ).fetchall()
    if len(candidates) != 1 or candidates[0][0] != 1:
        raise OperationRefusal('operation_candidate_unproven')
    value: JsonObject = dict(
        version=1,
        reason=REBASED_REVIEW_REASON,
        task_id=inputs.task_id,
        role=inputs.role,
        from_candidate=old.candidate_sha,
        candidate_sha=inputs.candidate_sha,
        onto=onto,
        rebased_event_id=rebased_event_id,
        predecessor_operation=previous['operation_digest'],
        predecessor_intent=previous['digest'],
        old_inputs_digest=ledger._digest(previous['inputs']),
        new_inputs_digest=ledger._digest(ledger._raw_inputs(inputs)),
        authority_digest=ledger._repair_authority(inputs),
    )
    value['receipt_digest'] = ledger._digest(value)
    return value


def authorize_review_repair(store: Store, inputs: OperationInputs, previous: JsonObject, records: list[JsonObject]) -> OperationInputs:
    now = time.time()
    try:
        value = _review_repair_receipt(store, inputs, previous, records)
        existing = [
            r for r in review_authorizations(store)
            if r.get('reason') == 'REVIEW_CANDIDATE_REPAIR'
            and (r['implementation_intent'], r['role']) == (value['implementation_intent'], value['role'])
        ]
    except OperationRefusal as exc:
        if str(exc) != 'operation_input_authorization_required':
            raise
        value = _review_rebased_receipt(store, inputs, previous, records, before_time=now)
        existing = [
            r for r in review_authorizations(store)
            if r.get('reason') == REBASED_REVIEW_REASON
            and (r['rebased_event_id'], r['role']) == (value['rebased_event_id'], value['role'])
        ]
    if existing and existing != [value]:
        raise OperationRefusal('operation_authorization_conflict')
    if not existing:
        store.conn.execute('INSERT INTO audit_events VALUES (?,?,?,?)',
                           (str(uuid.uuid4()), REPAIR_EVENT, json.dumps(value, sort_keys=True), now))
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
    if receipts[0].get('reason') == MODEL_REFRESH_REASON:
        receipt_time = _repair_receipt_created_at(store, str(receipts[0]['receipt_digest']))
        expected = _review_model_refresh_receipt(
            store,
            current,
            previous[-1],
            prefix,
            command=value.get('command'),
            before_time=receipt_time,
            expected_evidence_id=str(receipts[0]['predecessor_evidence_id']),
        )
    elif receipts[0].get('reason') == REBASED_REVIEW_REASON:
        receipt_rowid, receipt_time = _repair_receipt_position(store, str(receipts[0]['receipt_digest']))
        expected = _review_rebased_receipt(
            store, current, previous[-1], prefix, before_time=receipt_time, max_rowid=receipt_rowid,
        )
    else:
        expected = _review_repair_receipt(store, current, previous[-1], prefix)
    if receipts[0] != expected:
        raise OperationRefusal('operation_authorization_invalid')


def _repair_receipt_position(store: Store, receipt_digest: str) -> tuple[int, float]:
    for row in store.conn.execute('SELECT rowid, payload, created_at FROM audit_events WHERE event_type=? ORDER BY rowid', (REPAIR_EVENT,)):
        data = json.loads(row['payload'])
        if isinstance(data, dict) and data.get('receipt_digest') == receipt_digest:
            return int(row['rowid']), float(row['created_at'])
    raise OperationRefusal('operation_authorization_invalid')


def _repair_receipt_created_at(store: Store, receipt_digest: str) -> float:
    return _repair_receipt_position(store, receipt_digest)[1]
