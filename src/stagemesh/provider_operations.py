"""Durable provider dispatch reservations in the existing Store ledger.

Only trusted runtime code calls this module. A reservation is consumed before
launch; neither process death nor missing output proves that it is safe to retry.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
import re
import time
import uuid
import sqlite3
from pathlib import Path

from .domain import ExecutionKind, ExecutionStatus
from .persistence import Store
from .review_identity import valid_command_snapshot

JsonObject = dict[str, object]

EVENT = 'provider.operation'
AUTH_EVENT = 'provider.operation_authorized'
ROLES = frozenset({'IMPLEMENT', 'PLANNER', 'CHALLENGER', 'REVIEW_NORMAL', 'REVIEW_ADVERSE'})
_COMMON = {'version', 'event', 'task_id', 'operation_digest', 'previous_digest', 'digest'}
_FIELDS = {
    'intent': {'inputs', 'attempt', 'execution_id', 'claim_id', 'command', 'candidate_ids'},
    'process': {'intent_digest', 'pid', 'process_create_time', 'boot_id', 'executable'},
    'terminal': {'intent_digest', 'status', 'result', 'candidate_sha'},
}


class OperationRefusal(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _hex(value: object, lengths: tuple[int, ...] = (64,)) -> bool:
    return isinstance(value, str) and len(value) in lengths and re.fullmatch('[0-9a-f]+', value) is not None


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() == value and '\0' not in value


@dataclass(frozen=True)
class OperationInputs:
    task_id: str
    repository: str
    baseline_sha: str
    contract_digest: str
    workload_digest: str | None
    role: str
    candidate_sha: str | None
    plan_digest: str | None
    challenge_digest: str | None
    approval_digest: str | None
    authorization_digest: str | None = None

    def validate(self) -> None:
        if not _text(self.task_id) or self.role not in ROLES:
            raise OperationRefusal('operation_inputs_invalid')
        if not isinstance(self.repository, str) or re.fullmatch('[a-z0-9_.-]+/[a-z0-9_.-]+', self.repository) is None:
            raise OperationRefusal('operation_inputs_invalid')
        if not _hex(self.baseline_sha, (40, 64)) or not _hex(self.contract_digest):
            raise OperationRefusal('operation_inputs_invalid')
        if self.candidate_sha is not None and not _hex(self.candidate_sha, (40, 64)):
            raise OperationRefusal('operation_inputs_invalid')
        if any(item is not None and not _hex(item) for item in (self.workload_digest, self.plan_digest, self.challenge_digest, self.approval_digest, self.authorization_digest)):
            raise OperationRefusal('operation_inputs_invalid')

    @property
    def operation_digest(self) -> str:
        return _digest(asdict(self))

    @property
    def scope(self) -> tuple[str, str]:
        # A plan/candidate change is not itself authorization for another budget.
        return (self.task_id, self.role)


@dataclass(frozen=True)
class DispatchIntent:
    operation_digest: str
    intent_digest: str
    execution_id: str
    attempt: int
    checkpoint: JsonObject | None = None


def _unique(pairs: list[tuple[str, object]]) -> JsonObject:
    result: JsonObject = {}
    for key, value in pairs:
        if key in result:
            raise OperationRefusal('operation_history_invalid')
        result[key] = value
    return result


def _input(value: object) -> OperationInputs:
    try:
        if not isinstance(value, dict) or set(value) != set(OperationInputs.__dataclass_fields__):
            raise ValueError('fields')
        result = OperationInputs(**value)
        result.validate()
        return result
    except (ValueError, TypeError) as exc:
        raise OperationRefusal('operation_history_invalid') from exc


def _history(store: Store) -> list[JsonObject]:
    try:
        from .provider_review_operations import review_authorizations
        from .provider_planning_operations import planning_authorizations
        _authorizations(store)
        review_authorizations(store)
        planning_authorizations(store)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise OperationRefusal('operation_authorization_invalid') from exc
    records: list[JsonObject] = []
    chains: dict[str, str] = {}
    intents: dict[str, list[JsonObject]] = {}
    executions: set[str] = set()
    for row in store.conn.execute('SELECT rowid,payload FROM audit_events WHERE event_type=? ORDER BY rowid', (EVENT,)):
        try:
            value = json.loads(row['payload'], object_pairs_hook=_unique)
            if not isinstance(value, dict) or value.get('event') not in _FIELDS:
                raise ValueError('event')
            if set(value) != _COMMON | _FIELDS[value['event']] or type(value['version']) is not int or value['version'] != 1:
                raise ValueError('fields')
            if not _text(value['task_id']) or not _hex(value['operation_digest']):
                raise ValueError('scope')
            if value['digest'] != _digest({key: val for key, val in value.items() if key != 'digest'}):
                raise ValueError('digest')
            key = value['operation_digest']
            if value['previous_digest'] != chains.get(key):
                raise ValueError('chain')
            if value['event'] == 'intent':
                _validate_replacement(store, value, intents.get(key, []), records, rowid=int(row['rowid']))
                _validate_intent(store, value, intents.get(key, []), executions)
                intents.setdefault(key, []).append(value)
                executions.add(value['execution_id'])
            else:
                owners = intents.get(key, [])
                if not owners or owners[-1]['digest'] != value['intent_digest'] or owners[-1]['task_id'] != value['task_id']:
                    raise ValueError('intent binding')
                preceding = [r for r in records if r.get('intent_digest') == value['intent_digest']]
                if any(r['event'] == 'terminal' or r['event'] == value['event'] for r in preceding):
                    raise ValueError('duplicate or post-terminal event')
                _validate_outcome(store, value, owners[-1])
            chains[key] = value['digest']
            records.append(value)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise OperationRefusal('operation_history_invalid') from exc
    return records


def _validate_replacement(
    store: Store, value: JsonObject, previous: list[JsonObject], records: list[JsonObject], *, rowid: int,
) -> None:
    if previous:
        if (len(previous) >= 1 if _infrastructure_recovery(store, _input(value['inputs'])) else _consumed_attempts(previous, records) >= 2):
            raise ValueError('operation budget exceeded')
        terminal = [r for r in records if r['event'] == 'terminal' and r['intent_digest'] == previous[-1]['digest']]
        if len(terminal) != 1 or terminal[0]['status'] not in (ExecutionStatus.FAILED, 'NOT_STARTED') or value['candidate_ids'] != previous[-1]['candidate_ids'] or terminal[0]['candidate_sha'] != _input(previous[-1]['inputs']).candidate_sha:
            raise ValueError('unproven replacement')
    current = _input(value['inputs'])
    if current.authorization_digest is not None:
        _validate_authorized_transition(store, value, records, rowid=rowid)
    else:
        latest = next((r for r in reversed(records) if r['event'] == 'intent' and _input(r['inputs']).scope == current.scope), None)
        if latest is not None and latest['operation_digest'] != value['operation_digest']:
            _require_baseline_restart(store, current, latest, records, upper_rowid=rowid)


def _validate_intent(store: Store, value: JsonObject, previous: list[JsonObject], executions: set[str]) -> None:
    current = _input(value['inputs'])
    if current.operation_digest != value['operation_digest'] or current.task_id != value['task_id']:
        raise ValueError('inputs')
    if type(value['attempt']) is not int or value['attempt'] != len(previous) + 1:
        raise ValueError('attempt')
    command = value['command']
    if not isinstance(command, dict) or not _valid_command(command):
        raise ValueError('command')
    _validate_claim(store, value['claim_id'], current.task_id, active=False)
    if not isinstance(value['candidate_ids'], list) or any(not _text(v) for v in value['candidate_ids']) or len(set(value['candidate_ids'])) != len(value['candidate_ids']):
        raise ValueError('candidate snapshot')
    if value['execution_id'] in executions:
        raise ValueError('execution reused')
    execution = store.conn.execute('SELECT * FROM executions WHERE id=?', (value['execution_id'],)).fetchone()
    kind = ExecutionKind.IMPLEMENTATION if current.role == 'IMPLEMENT' else ExecutionKind.REVIEW
    if execution is None or (execution['task_id'], execution['actor'], execution['kind'], execution['claim_id']) != (current.task_id, command['provider'], kind, value['claim_id']):
        raise ValueError('execution identity')


def _validate_process(store: Store, value: JsonObject, intent: JsonObject) -> None:
    if type(value['pid']) is not int or value['pid'] <= 0 or not _text(value['boot_id']) or not _text(value['executable']):
        raise ValueError('process')
    created = value['process_create_time']
    if not isinstance(created, (int, float)) or isinstance(created, bool) or not math.isfinite(created) or created <= 0:
        raise ValueError('process time')
    row = store.conn.execute('SELECT * FROM executions WHERE id=?', (intent['execution_id'],)).fetchone()
    fields = ('pid', 'process_create_time', 'boot_id', 'executable')
    if any(row[key] != value[key] for key in fields):
        cleanup = _cleanup_receipt(store, row)
        if cleanup['previous_process_identity'] != {key: value[key] for key in fields}:
            raise ValueError('process identity changed')


def _workspace_binding_refused(store: Store, intent: JsonObject) -> bool:
    from .workspace_guard import EXTERNAL_WORKSPACE_MUTATION

    if _input(intent['inputs']).role != 'IMPLEMENT':
        return False
    events = store.task_audit_events(EXTERNAL_WORKSPACE_MUTATION, str(intent['task_id']))
    details = (json.loads(row['payload'], object_pairs_hook=_unique) for row in events)
    return sum(
        isinstance(detail, dict)
        and detail.get('execution_id') == intent['execution_id']
        and detail.get('claim_id') == intent['claim_id']
        and detail.get('stage') == 'IMPLEMENTATION:before_launch'
        for detail in details
    ) == 1


def _validate_outcome(store: Store, value: JsonObject, intent: JsonObject) -> None:
    if value['event'] == 'process':
        _validate_process(store, value, intent)
        return
    if value['status'] not in (ExecutionStatus.FAILED, ExecutionStatus.SUCCEEDED, ExecutionStatus.UNKNOWN, 'NOT_STARTED'):
        raise ValueError('outcome')
    if value['result'] is not None and not _text(value['result']):
        raise ValueError('result')
    if value['candidate_sha'] is not None and not _hex(value['candidate_sha'], (40, 64)):
        raise ValueError('candidate')
    row = store.conn.execute('SELECT * FROM executions WHERE id=?', (intent['execution_id'],)).fetchone()
    if value['status'] == 'NOT_STARTED':
        from .workspace_guard import EXTERNAL_WORKSPACE_MUTATION

        planning_revoked = (
            value['result'] in {'provider_not_authorized', 'planning_dispatch_authority_changed'}
            and _input(intent['inputs']).role in {'PLANNER', 'CHALLENGER'}
        )
        if (value['result'] not in {'provider_unavailable', 'agy_settings_unavailable'}
                and not planning_revoked
                and not (value['result'] == EXTERNAL_WORKSPACE_MUTATION and _workspace_binding_refused(store, intent))):
            raise ValueError('no-start reason invalid')
        if row['status'] != ExecutionStatus.FAILED or row['pid'] is not None or row['result'] != value['result'] or row['candidate_sha'] != value['candidate_sha']:
            raise ValueError('no-start evidence invalid')
        return
    if value['status'] == ExecutionStatus.UNKNOWN:
        cleanup = _cleanup_receipt(store, row)
        if cleanup['reason'] != value['result'] or row['candidate_sha'] != value['candidate_sha']:
            raise ValueError('unknown execution changed')
        return
    if (row['status'], row['result'], row['candidate_sha']) != (value['status'], value['result'], value['candidate_sha']):
        raise ValueError('terminal execution changed')


def _cleanup_receipt(store: Store, row: sqlite3.Row) -> JsonObject:
    if row['status'] != ExecutionStatus.RUNNING or row['result'] != 'cleanup_incomplete' or row['process_create_time'] is not None:
        raise ValueError('unresolved ownership lost')
    matches = []
    for event in store.conn.execute("SELECT payload FROM audit_events WHERE event_type='execution.cleanup_incomplete'"):
        value = json.loads(event[0], object_pairs_hook=_unique)
        if not isinstance(value, dict):
            raise ValueError('cleanup receipt malformed')
        if value.get('execution_id') == row['id']:
            matches.append(value)
    if len(matches) != 1 or matches[0].get('task_id') != row['task_id']:
        raise ValueError('cleanup receipt missing or duplicated')
    return matches[0]


def _valid_command(command: object) -> bool:
    return (isinstance(command, dict) and valid_command_snapshot(command)
            and set(command) == {'provider', 'command_digest', 'alias_digests'}
            and _text(command['provider']) and command['alias_digests'] == sorted(set(command['alias_digests'])))


def _validate_claim(store: Store, claim_id: object, task: str, *, active: bool) -> None:
    if claim_id is None:
        return
    if not _text(claim_id):
        raise OperationRefusal('operation_claim_invalid')
    row = store.conn.execute('SELECT * FROM claims WHERE id=?', (claim_id,)).fetchone()
    if row is None or row['task_id'] != task or (active and row['active'] != 1):
        raise OperationRefusal('operation_claim_invalid')


def _append(store: Store, event: str, task: str, operation: str, history: list[JsonObject], **fields: object) -> JsonObject:
    previous = [r for r in history if r['operation_digest'] == operation]
    value = dict(version=1, event=event, task_id=task, operation_digest=operation,
                 previous_digest=previous[-1]['digest'] if previous else None, **fields)
    value['digest'] = _digest(value)
    store.conn.execute('INSERT INTO audit_events VALUES (?,?,?,?)', (str(uuid.uuid4()), EVENT, json.dumps(value, sort_keys=True), time.time()))
    return value


def reserve_attempt(
    store: Store, inputs: OperationInputs, *, claim_id: str | None, command: JsonObject,
    checkpoint_window_at: float | None = None, provider_hard_seconds: float | None = None,
) -> DispatchIntent:
    inputs.validate()
    if not _valid_command(command):
        raise OperationRefusal('operation_command_invalid')
    with store.conn.atomic():
        history = _history(store)
        _validate_claim(store, claim_id, inputs.task_id, active=True)
        inputs = _repair_inputs(store, inputs, claim_id, history, command=command,
                                checkpoint_window_at=checkpoint_window_at, provider_hard_seconds=provider_hard_seconds)
        if inputs.role == 'CHALLENGER' and inputs.challenge_digest is not None:
            from .provider_planning_operations import validate_legacy_dispatch
            validate_legacy_dispatch(store, inputs, command)
        if problem := recovery_problem(store, task_id=inputs.task_id, allow_review_owner=True):
            raise OperationRefusal(problem)
        intents = [r for r in history if r['event'] == 'intent']
        same_scope = [r for r in intents if r['operation_digest'] == inputs.operation_digest]
        candidates = sorted(row[0] for row in store.conn.execute('SELECT id FROM candidates WHERE task_id=?', (inputs.task_id,)))
        infrastructure_recovery = _infrastructure_recovery(store, inputs)
        checkpoint = _checkpoint_dispatch(store, inputs)
        if same_scope:
            previous = same_scope[-1]
            if candidates != previous['candidate_ids']:
                raise OperationRefusal('operation_candidate_recorded')
            terminal = [r for r in history if r['event'] == 'terminal' and r['intent_digest'] == previous['digest']]
            if not terminal or terminal[0]['status'] == ExecutionStatus.UNKNOWN:
                raise OperationRefusal('operation_unknown')
            if terminal[0]['candidate_sha'] != inputs.candidate_sha:
                raise OperationRefusal('operation_candidate_recorded')
            if terminal[0]['status'] == ExecutionStatus.SUCCEEDED:
                raise OperationRefusal('operation_completed')
            if infrastructure_recovery or checkpoint is not None or _consumed_attempts(same_scope, history) >= 2:
                raise OperationRefusal('operation_exhausted')
        _require_selected_actor_approval(store, inputs, command)
        execution_id = store.start_execution(task_id=inputs.task_id, claim_id=claim_id,
            kind=ExecutionKind.IMPLEMENTATION if inputs.role == 'IMPLEMENT' else ExecutionKind.REVIEW,
            actor=command['provider'], candidate_sha=inputs.candidate_sha)
        value = _append(store, 'intent', inputs.task_id, inputs.operation_digest, history,
                        inputs=asdict(inputs), attempt=len(same_scope) + 1, execution_id=execution_id,
                        claim_id=claim_id, command=command, candidate_ids=candidates)
        if infrastructure_recovery or checkpoint is not None:
            rowid = int(store.conn.execute('SELECT last_insert_rowid()').fetchone()[0])
            _validate_replacement(store, value, same_scope, history, rowid=rowid)
        _validate_intent(store, value, same_scope, {str(r['execution_id']) for r in intents})
        return DispatchIntent(inputs.operation_digest, str(value['digest']), execution_id, len(same_scope) + 1, checkpoint)


def _intent(history: list[JsonObject], receipt: DispatchIntent) -> JsonObject:
    matches = [r for r in history if r['event'] == 'intent' and r['digest'] == receipt.intent_digest]
    if len(matches) != 1:
        raise OperationRefusal('operation_intent_missing')
    row = matches[0]
    if (row['operation_digest'], row['execution_id'], row['attempt']) != (receipt.operation_digest, receipt.execution_id, receipt.attempt):
        raise OperationRefusal('operation_intent_mismatch')
    return row


def bind_process(store: Store, receipt: DispatchIntent, *, pid: int, process_create_time: float, boot_id: str, executable: str) -> None:
    fields = dict(pid=pid, process_create_time=process_create_time, boot_id=boot_id, executable=executable)
    with store.conn.atomic():
        history = _history(store)
        intent = _intent(history, receipt)
        previous = [r for r in history if r.get('intent_digest') == receipt.intent_digest]
        if previous:
            if len(previous) == 1 and previous[0]['event'] == 'process' and all(previous[0][k] == v for k, v in fields.items()):
                return
            raise OperationRefusal('operation_process_conflict')
        store.conn.execute('UPDATE executions SET pid=?,process_create_time=?,boot_id=?,executable=? WHERE id=?',
                           (pid, process_create_time, boot_id, executable, receipt.execution_id))
        value = _append(store, 'process', str(intent['task_id']), receipt.operation_digest, history, intent_digest=receipt.intent_digest, **fields)
        _validate_outcome(store, value, intent)


def finish_attempt(store: Store, receipt: DispatchIntent, status: ExecutionStatus, *, result: str | None = None, candidate_sha: str | None = None, publish: Callable[[], None] | None = None) -> None:
    """Called only after runtime confirms process cleanup; UNKNOWN retains ownership."""
    with store.conn.atomic():
        history = _history(store)
        intent = _intent(history, receipt)
        execution = store.conn.execute('SELECT * FROM executions WHERE id=?', (receipt.execution_id,)).fetchone()
        candidate = candidate_sha or execution['candidate_sha']
        fields = dict(status=str(status), result=result, candidate_sha=candidate)
        previous = [r for r in history if r['event'] == 'terminal' and r['intent_digest'] == receipt.intent_digest]
        if previous:
            if all(previous[0][k] == v for k, v in fields.items()):
                return
            raise OperationRefusal('operation_terminal_conflict')
        if execution['status'] != ExecutionStatus.RUNNING:
            raise OperationRefusal('operation_execution_not_running')
        _publish_outcome(publish, status)
        if status == ExecutionStatus.UNKNOWN:
            if not _text(result) or candidate != execution['candidate_sha']:
                raise OperationRefusal('operation_unknown_outcome_invalid')
            store.retain_execution_for_cleanup(receipt.execution_id, str(result))
        else:
            store.finish_execution(receipt.execution_id, status, candidate, result=result, _operation_receipt_digest=receipt.intent_digest)
        value = _append(store, 'terminal', str(intent['task_id']), receipt.operation_digest, history, intent_digest=receipt.intent_digest, **fields)
        _validate_outcome(store, value, intent)


def _publish_outcome(publish: Callable[[], None] | None, status: ExecutionStatus) -> None:
    if publish is not None:
        if status == ExecutionStatus.UNKNOWN:
            raise OperationRefusal('operation_publication_unconfirmed')
        publish()


def _current_delivery_inputs(store: Store, project: object, task: str, role: str) -> OperationInputs | None:
    """Bind an implementation dispatch to current protected authority, not argv."""
    from pathlib import Path
    from .config import load_config
    from .contracts import bind_contract, bound_contract_from_record
    from .workload_preflight import preflight_workload, frozen_workload_selection_problem, workload_identity

    if not isinstance(project, Path):
        raise OperationRefusal('operation_project_invalid')
    config = load_config(project)
    if not delivery_operation_required(store, project, task, governance_profile=config.governance_profile):
        return None
    report = preflight_workload(project, store)
    problem = frozen_workload_selection_problem(project, store, task, report=report)
    if problem:
        raise OperationRefusal(problem)
    workload = workload_identity(report, task) if report.get('configured') else None
    if report.get('configured') and workload is None:
        raise OperationRefusal('operation_workload_missing')
    record = store.task_contract(task)
    baseline = store.task_baseline(task)
    if record is None or baseline is None:
        raise OperationRefusal('operation_contract_missing')
    bound = bound_contract_from_record(dict(record))
    current = bind_contract(project, task, baseline_sha=baseline)
    if bound.digest != current.digest or bound.baseline_sha != baseline:
        raise OperationRefusal('operation_contract_changed')
    if not config.github.owner or not config.github.repo:
        raise OperationRefusal('operation_repository_missing')
    plan, challenge, approval = _implementation_planning(store, project, task, str(baseline), str(bound.digest),
        boundary='task_pickup')  # Collect authority; reservation verifies the actual selected actor.
    candidate = store.latest_candidate(task)
    if candidate is not None:
        from .recovery import _candidate_superseded
        if _candidate_superseded(store, task, str(candidate['sha'])):
            candidate = None
    result = OperationInputs(task, f'{config.github.owner}/{config.github.repo}'.casefold(), str(baseline), str(bound.digest),
        None if workload is None else _digest({'task_id': task, **workload}), role,
        None if candidate is None else str(candidate['sha']), plan, challenge, approval)
    result.validate()
    return result


def delivery_operation_required(store: Store, project: Path, task: str, *, governance_profile: str | None) -> bool:
    """Recognize the same durable delivery scope before reservation and when projecting capacity."""
    from .exact_delivery import required

    history = _history(store)
    return governance_profile == 'governed-sdd' or required(store, task, project) or any(row['task_id'] == task for row in history)


def _implementation_planning(store: Store, project: object, task: str, baseline: str, contract: str, *, boundary: str) -> tuple[str | None, str | None, str | None]:
    from pathlib import Path
    from .config import load_config
    from .spec_planning import (
        check_accountable_approval, evaluate_planning_gate,
        freeze_planning_spec, freeze_planning_challenge, load_planning_artifacts, load_planning_challenge,
    )
    if not isinstance(project, Path):
        raise OperationRefusal('operation_project_invalid')
    config = load_config(project)
    spec, approval = load_planning_artifacts(project, task)
    challenge = load_planning_challenge(project, task)
    accountable = check_accountable_approval(store, project, task, boundary,
                                             contract_hash=contract, baseline_sha=baseline, record_refusal=False)
    if accountable is not None:
        if not accountable.allowed:
            raise OperationRefusal('operation_approval_not_current')
    else:
        gate = evaluate_planning_gate(enabled=config.require_approved_spec, spec_payload=spec, approval=approval,
                                     contract_hash=contract, baseline_sha=baseline,
                                     require_challenge=config.require_plan_challenge, challenge_payload=challenge)
        if not gate.allowed:
            raise OperationRefusal('operation_planning_not_approved')
    return (None if spec is None else str(freeze_planning_spec(spec).digest),
            None if challenge is None else str(freeze_planning_challenge(challenge).digest),
            None if approval is None else _digest(approval))



def _require_selected_actor_approval(store: Store, inputs: OperationInputs, command: JsonObject) -> None:
    """Check current authority and actual selected actor before creating a delivery execution."""
    from .exact_delivery import project_root
    from .spec_planning import check_accountable_approval

    if inputs.role not in {'IMPLEMENT', 'REVIEW_NORMAL', 'REVIEW_ADVERSE'}:
        return
    project = project_root(store)
    if project is None:
        if inputs.approval_digest is not None:
            raise OperationRefusal('operation_project_invalid')
        return  # Existing ungoverned standalone ledger consumers have no project policy.
    review = inputs.role != 'IMPLEMENT'
    decision = check_accountable_approval(
        store, project, inputs.task_id, 'review_dispatch' if review else 'implementation_dispatch',
        candidate_sha=inputs.candidate_sha if review else None,
        implementers=() if review else (str(command['provider']),),
        reviewers=(str(command['provider']),) if review else (),
        contract_hash=inputs.contract_digest, baseline_sha=inputs.baseline_sha, record_refusal=False,
    )
    if decision is not None and not decision.allowed:
        raise OperationRefusal('operation_approval_not_current')
    if decision is None and inputs.approval_digest is None:
        return
    current = _current_delivery_inputs(store, project, inputs.task_id, inputs.role)
    if current is None or _raw_inputs(current) != _raw_inputs(inputs):
        raise OperationRefusal('operation_approval_inputs_changed')

def finish_execution(store: Store, execution_id: str, status: ExecutionStatus, candidate_sha: str | None = None, *, result: str | None = None) -> None:
    """Use the same terminal receipt for an operation-owned execution; legacy otherwise."""
    intents = [r for r in _history(store) if r['event'] == 'intent' and r['execution_id'] == execution_id]
    if not intents:
        store.finish_execution(execution_id, status, candidate_sha, result=result)
        return
    intent = intents[0]
    attempt = intent['attempt']
    if not isinstance(attempt, int) or isinstance(attempt, bool):
        raise OperationRefusal('operation_history_invalid')
    finish_attempt(store, DispatchIntent(str(intent['operation_digest']), str(intent['digest']), execution_id, attempt),
                   status, candidate_sha=candidate_sha, result=result)


def recovery_problem(store: Store, *, task_id: str | None = None, execution_id: str | None = None, project: Path | None = None, allow_review_owner: bool = False) -> str | None:
    """An unconfirmed dispatch remains held even when its process is now dead."""
    try:
        history = _history(store)
    except OperationRefusal as exc:
        return exc.code
    for intent in history:
        if intent['event'] != 'intent':
            continue
        if task_id is not None and intent['task_id'] != task_id:
            continue
        if execution_id is not None and intent['execution_id'] != execution_id:
            continue
        terminal = [r for r in history if r['event'] == 'terminal' and r['intent_digest'] == intent['digest']]
        if not terminal or terminal[0]['status'] == ExecutionStatus.UNKNOWN:
            return 'operation_unknown'
    try:
        return _legacy_recovery_problem(store, history, task_id, execution_id, project, allow_review_owner)
    except (ValueError, TypeError, KeyError):
        return 'operation_authority_invalid'


def _legacy_recovery_problem(store: Store, history: list[JsonObject], task: str | None, execution: str | None, project: Path | None, allow_review_owner: bool) -> str | None:
    from .config import load_config
    from .exact_delivery import project_root, required
    from .process_identity import classify_process, process_identity
    from .provider_review_operations import is_current_review_owner
    owned = {row['execution_id'] for row in history if row['event'] == 'intent'}
    prior_tasks = {row['task_id'] for row in history}
    rows = [row for row in store.conn.execute("SELECT * FROM executions WHERE status IN ('RUNNING','UNKNOWN') AND kind IN ('IMPLEMENTATION','REVIEW')")
            if row['id'] not in owned and (task is None or row['task_id'] == task) and (execution is None or row['id'] == execution)]
    if not rows:
        return None
    root = project_root(store, project)
    governed = root is not None and load_config(root).governance_profile == 'governed-sdd'
    for row in rows:
        if not (governed or row['task_id'] in prior_tasks or required(store, row['task_id'], root)):
            continue
        saved = store.execution_process_identity(row['id'])
        state = classify_process(saved, process_identity(saved.pid))
        if allow_review_owner and row['status'] == ExecutionStatus.RUNNING and state == 'LIVE' and is_current_review_owner(store, row['id']):
            continue
        if row['status'] == ExecutionStatus.UNKNOWN or state != 'LIVE':
            # A dead process without its original terminal proof is still an unknown side effect.
            return 'legacy_operation_unknown'
        return 'legacy_operation_live'
    return None


def _raw_inputs(inputs: OperationInputs) -> JsonObject:
    return asdict(replace(inputs, authorization_digest=None))



def _restart_events(store: Store, task_id: str, event: str, after: int, before: int | None):
    return store.conn.execute(
        "SELECT rowid,payload FROM audit_events WHERE event_type=? AND rowid>? "
        "AND (? IS NULL OR rowid<?) "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
        "ORDER BY rowid",
        (event, after, before, before, task_id),
    )


def _restart_baseline(
    store: Store, current: OperationInputs, previous: OperationInputs, terminal_candidate: object,
    after: int, before: int | None,
) -> int:
    baseline = previous.baseline_sha
    selected = None
    for row in _restart_events(store, current.task_id, 'task.baseline_advanced', after, before):
        event = json.loads(row['payload'], object_pairs_hook=_unique)
        superseded = event.get('superseded_candidates')
        prior_candidates = (previous.candidate_sha, terminal_candidate) if selected is None else ()
        if (event.get('operator_action') != 'ADVANCE_BASELINE' or event.get('worktree_reset') is not True
                or event.get('old_baseline') != baseline or not _hex(event.get('new_baseline'), (40, 64))
                or event['new_baseline'] == baseline or not isinstance(superseded, list)
                or any(sha is not None and sha not in superseded for sha in prior_candidates)
                or (current.candidate_sha is not None and current.candidate_sha in superseded)):
            raise OperationRefusal('operation_input_authorization_required')
        baseline = str(event['new_baseline'])
        selected = int(row['rowid'])
    if selected is None or baseline != current.baseline_sha:
        raise OperationRefusal('operation_input_authorization_required')
    return selected


def _restart_candidate_proven(store: Store, current: OperationInputs, records: list[JsonObject]) -> bool:
    if current.role == 'IMPLEMENT':
        return current.candidate_sha is None
    if current.candidate_sha is None:
        return False
    candidate = store.conn.execute(
        'SELECT durable_handoff FROM candidates WHERE task_id=? AND sha=?',
        (current.task_id, current.candidate_sha),
    ).fetchone()
    if candidate is None or candidate['durable_handoff'] != 1:
        return False
    implementation = next(
        (r for r in reversed(records) if r['event'] == 'intent'
         and _input(r['inputs']).scope == (current.task_id, 'IMPLEMENT')), None,
    )
    if implementation is None:
        return False
    inputs = _input(implementation['inputs'])
    if _raw_inputs(inputs) != _raw_inputs(replace(current, role='IMPLEMENT', candidate_sha=inputs.candidate_sha)):
        return False
    return any(
        r['event'] == 'terminal' and r['intent_digest'] == implementation['digest']
        and r['status'] == ExecutionStatus.SUCCEEDED and r['candidate_sha'] == current.candidate_sha
        for r in records
    )


def _require_baseline_restart(
    store: Store, current: OperationInputs, latest: JsonObject, records: list[JsonObject],
    *, upper_rowid: int | None = None,
) -> None:
    """Use only an audited workspace reset and a subsequent exact accountable approval."""
    old = _input(latest['inputs'])
    if (current.role not in {'IMPLEMENT', 'REVIEW_NORMAL', 'REVIEW_ADVERSE'}
            or old.baseline_sha == current.baseline_sha
            or not (current.plan_digest and current.challenge_digest and current.approval_digest)
            or current.approval_digest == old.approval_digest
            or replace(old, baseline_sha=current.baseline_sha, candidate_sha=current.candidate_sha,
                       plan_digest=current.plan_digest, challenge_digest=current.challenge_digest,
                       approval_digest=current.approval_digest, authorization_digest=None) != current
            or not _restart_candidate_proven(store, current, records)):
        raise OperationRefusal('operation_input_authorization_required')
    previous = store.conn.execute(
        "SELECT rowid FROM audit_events WHERE event_type=? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.digest')=?",
        (EVENT, latest['digest']),
    ).fetchone()
    terminal = next((r for r in records if r['event'] == 'terminal' and r['intent_digest'] == latest['digest']), None)
    if previous is None or terminal is None or terminal['status'] not in {ExecutionStatus.SUCCEEDED, ExecutionStatus.FAILED, 'NOT_STARTED'}:
        raise OperationRefusal('operation_input_authorization_required')
    reset = _restart_baseline(store, current, old, terminal['candidate_sha'], int(previous['rowid']), upper_rowid)
    approvals = list(_restart_events(store, current.task_id, 'planning_approval_recorded', reset, upper_rowid))
    approval = json.loads(approvals[-1]['payload'], object_pairs_hook=_unique) if approvals else {}
    if ((approval.get('version'), approval.get('decision'), approval.get('baseline_sha'), approval.get('contract_hash'),
         approval.get('planning_spec_hash'), approval.get('planning_challenge_hash'), _digest(approval))
            != (2, 'approve', current.baseline_sha, current.contract_digest, current.plan_digest,
                current.challenge_digest, current.approval_digest)):
        raise OperationRefusal('operation_input_authorization_required')


def _repair_inputs(
    store: Store, inputs: OperationInputs, claim_id: str | None, history: list[JsonObject], *, command: JsonObject | None = None,
    checkpoint_window_at: float | None = None, provider_hard_seconds: float | None = None,
) -> OperationInputs:
    previous = [r for r in history if r['event'] == 'intent' and _input(r['inputs']).scope == inputs.scope]
    if not previous:
        if inputs.authorization_digest is not None:
            raise OperationRefusal('operation_input_authorization_required')
        if inputs.role in {'PLANNER', 'CHALLENGER'} and inputs.plan_digest is not None:
            from .provider_planning_operations import authorize_initial_planning
            return authorize_initial_planning(store, inputs, history)
        return inputs
    latest = previous[-1]
    old = _input(latest['inputs'])
    if _raw_inputs(old) == _raw_inputs(inputs):
        if inputs.role == 'REVIEW_NORMAL':
            from .provider_review_operations import authorize_review_model_refresh, review_model_refresh_requested
            if review_model_refresh_requested():
                latest_terminal = [r for r in history if r['event'] == 'terminal' and r['intent_digest'] == latest['digest']]
                if len(latest_terminal) == 1 and latest_terminal[0]['status'] == ExecutionStatus.SUCCEEDED:
                    return authorize_review_model_refresh(store, inputs, latest, history, command=command)
        if inputs.role == 'IMPLEMENT' and inputs.candidate_sha is None:
            from .provider_infrastructure_recovery import consume, consume_checkpoint

            unreserved = replace(inputs, authorization_digest=None)
            if old.authorization_digest is None:
                return consume(store, unreserved, claim_id, history)
            checkpoint = consume_checkpoint(store, unreserved, claim_id, history, latest,
                                            window_at=checkpoint_window_at, hard_seconds=provider_hard_seconds)
            if checkpoint is not None:
                return checkpoint
        return replace(inputs, authorization_digest=old.authorization_digest)
    if recovery_problem(store, task_id=inputs.task_id, allow_review_owner=True):
        raise OperationRefusal('operation_input_authorization_required')
    if old.baseline_sha != inputs.baseline_sha and inputs.role in {'IMPLEMENT', 'REVIEW_NORMAL', 'REVIEW_ADVERSE'}:
        _require_baseline_restart(store, inputs, latest, history)
        return inputs
    if inputs.role in {'REVIEW_NORMAL', 'REVIEW_ADVERSE'}:
        from .provider_review_operations import authorize_review_repair
        return authorize_review_repair(store, inputs, latest, history)
    if inputs.role in {'PLANNER', 'CHALLENGER'}:
        from .provider_planning_operations import authorize_planning_transition
        return authorize_planning_transition(store, inputs, latest, history)
    if old.role != 'IMPLEMENT' or inputs.role != 'IMPLEMENT' or old.candidate_sha == inputs.candidate_sha:
        raise OperationRefusal('operation_input_authorization_required')
    if replace(old, candidate_sha=inputs.candidate_sha, authorization_digest=None) != replace(inputs, authorization_digest=None):
        raise OperationRefusal('operation_input_authorization_required')
    now = time.time()
    _repair_predecessor(store, latest, inputs, history, before_time=now)
    allowance = _repair_allowance(store, inputs, claim_id)
    payload: JsonObject = dict(version=1, reason='CANDIDATE_REPAIR', task_id=inputs.task_id,
        claim_id=claim_id, predecessor_operation=latest['operation_digest'], old_inputs_digest=_digest(latest['inputs']),
        new_inputs_digest=_digest(_raw_inputs(inputs)), authority_digest=_repair_authority(inputs), allowance=allowance)
    payload['receipt_digest'] = _digest(payload)
    authorizations = _authorizations(store)
    existing = [r for r in authorizations if r['allowance'] == allowance]
    if existing and existing != [payload]:
        raise OperationRefusal('operation_authorization_conflict')
    if not existing:
        store.conn.execute('INSERT INTO audit_events VALUES (?,?,?,?)',
                           (str(uuid.uuid4()), AUTH_EVENT, json.dumps(payload, sort_keys=True), now))
    return replace(inputs, authorization_digest=str(payload['receipt_digest']))


def _repair_authority(inputs: OperationInputs) -> str:
    return _digest({key: value for key, value in asdict(inputs).items()
                    if key not in {'candidate_sha', 'plan_digest', 'challenge_digest', 'approval_digest', 'authorization_digest'}})


def _repair_predecessor(
    store: Store,
    previous: JsonObject,
    inputs: OperationInputs,
    history: list[JsonObject],
    *,
    before_time: float | None = None,
    max_rowid: int | None = None,
) -> None:
    terminal = [r for r in history if r['event'] == 'terminal' and r['intent_digest'] == previous['digest']]
    if len(terminal) != 1 or terminal[0]['status'] != ExecutionStatus.SUCCEEDED:
        raise OperationRefusal('operation_input_authorization_required')
    prev_sha = terminal[0]['candidate_sha']
    if prev_sha == inputs.candidate_sha:
        return
    if not _text(prev_sha) or not _text(inputs.candidate_sha):
        raise OperationRefusal('operation_input_authorization_required')
    from .provider_review_operations import _audited_rebase_chain
    _audited_rebase_chain(
        store,
        inputs.task_id,
        str(prev_sha),
        str(inputs.candidate_sha),
        before_time=before_time,
        max_rowid=max_rowid,
    )


def _repair_allowance(store: Store, inputs: OperationInputs, claim_id: str | None) -> JsonObject:
    rows = store.conn.execute(
        "SELECT tr.*,ra.claim_id,ra.state,ra.kind FROM task_remediations tr "
        "JOIN retry_attempts ra ON ra.retry_event_id=tr.retry_event_id "
        "WHERE tr.task_id=? AND ra.claim_id=?", (inputs.task_id, claim_id)).fetchall()
    if len(rows) == 1:
        row = rows[0]
        if row['cleared'] != 0 or row['kind'] != 'remediation' or row['state'] != 'CLAIMED' or row['candidate_sha'] != inputs.candidate_sha:
            raise OperationRefusal('operation_input_authorization_required')
        allowance: JsonObject = {key: row[key] for key in ('id', 'task_id', 'stage', 'candidate_sha', 'budget_epoch', 'retry_event_id')}
        event = _repair_event(store, allowance)
        allowance['queue_digest'] = _digest(event)
    elif len(rows) == 0:
        if not _text(claim_id):
            raise OperationRefusal('operation_input_authorization_required')
        retries = store.conn.execute(
            "SELECT * FROM retry_attempts WHERE task_id=? AND claim_id=? AND kind='remediation' AND state='CLAIMED'",
            (inputs.task_id, claim_id),
        ).fetchall()
        if len(retries) != 1:
            raise OperationRefusal('operation_input_authorization_required')
        retry_event_id = str(retries[0]['retry_event_id'])
        event_row = store.conn.execute(
            "SELECT payload FROM audit_events WHERE id=? AND event_type='task.remediation_queued'",
            (retry_event_id,),
        ).fetchone()
        if event_row is None:
            raise OperationRefusal('operation_input_authorization_required')
        raw_event = json.loads(event_row[0], object_pairs_hook=_unique)
        if not isinstance(raw_event, dict) or raw_event.get('candidate_sha') != inputs.candidate_sha:
            raise OperationRefusal('operation_input_authorization_required')
        allowance = {
            'id': '',
            'task_id': inputs.task_id,
            'stage': raw_event.get('stage'),
            'candidate_sha': inputs.candidate_sha,
            'recovery_round': raw_event.get('recovery_round'),
            'recovery_action': raw_event.get('recovery_action'),
            'retry_event_id': retry_event_id,
        }
        event, round_event_id = _recovery_repair_event(store, allowance, require_id=False)
        allowance['id'] = f'recovery-round:{round_event_id}'
        allowance['queue_digest'] = _digest(event)
    else:
        raise OperationRefusal('operation_input_authorization_required')
    candidates = store.conn.execute('SELECT * FROM candidates WHERE task_id=? AND sha=?', (inputs.task_id, inputs.candidate_sha)).fetchall()
    if len(candidates) != 1 or candidates[0]['durable_handoff'] != 1:
        raise OperationRefusal('operation_candidate_unproven')
    return allowance


def _repair_event(store: Store, allowance: JsonObject) -> JsonObject:
    row = store.conn.execute("SELECT payload FROM audit_events WHERE id=? AND event_type='task.remediation_queued'", (allowance['retry_event_id'],)).fetchone()
    if row is None:
        raise OperationRefusal('operation_allowance_invalid')
    value = json.loads(row[0], object_pairs_hook=_unique)
    if not isinstance(value, dict) or any(value.get(key) != allowance[key] for key in ('task_id', 'candidate_sha', 'stage', 'budget_epoch')) or value.get('remediation_id') != allowance['id']:
        raise OperationRefusal('operation_allowance_invalid')
    if type(value.get('finding_count')) is not int or value['finding_count'] < 1:
        raise OperationRefusal('operation_allowance_invalid')
    return value


def _recovery_repair_event(store: Store, allowance: JsonObject, *, require_id: bool = True) -> tuple[JsonObject, str]:
    from .remediation_recovery import MAX_EXHAUSTION_ROUNDS, ROUND_EVENT

    retry_event_id = allowance.get('retry_event_id')
    if not _text(retry_event_id):
        raise OperationRefusal('operation_allowance_invalid')
    row = store.conn.execute(
        "SELECT rowid, payload FROM audit_events WHERE id=? AND event_type='task.remediation_queued'",
        (retry_event_id,),
    ).fetchone()
    if row is None:
        raise OperationRefusal('operation_allowance_invalid')
    value = json.loads(row['payload'], object_pairs_hook=_unique)
    if not isinstance(value, dict) or 'remediation_id' in value:
        raise OperationRefusal('operation_allowance_invalid')
    if any(value.get(key) != allowance[key] for key in ('task_id', 'candidate_sha', 'stage', 'recovery_round', 'recovery_action')):
        raise OperationRefusal('operation_allowance_invalid')
    if type(value.get('finding_count')) is not int or value['finding_count'] < 1:
        raise OperationRefusal('operation_allowance_invalid')
    if type(value.get('recovery_round')) is not int or not 1 <= value['recovery_round'] <= MAX_EXHAUSTION_ROUNDS:
        raise OperationRefusal('operation_allowance_invalid')
    if value.get('recovery_action') not in {'SWITCH_PROVIDER', 'REPAIR_WORKTREE'}:
        raise OperationRefusal('operation_allowance_invalid')
    if value.get('stage') not in {'VALIDATE', 'REVIEW', 'INTEGRATE'}:
        raise OperationRefusal('operation_allowance_invalid')
    round_rows = store.conn.execute(
        "SELECT id, payload FROM audit_events WHERE event_type=? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
        "AND rowid < ? ORDER BY rowid DESC",
        (ROUND_EVENT, allowance['task_id'], int(row['rowid'])),
    ).fetchall()
    matched_round_id: str | None = None
    for r in round_rows:
        parsed = json.loads(r['payload'], object_pairs_hook=_unique)
        if (
            isinstance(parsed, dict)
            and parsed.get('task_id') == allowance['task_id']
            and parsed.get('candidate_sha') == allowance['candidate_sha']
            and parsed.get('stage') == allowance['stage']
            and parsed.get('action') == allowance['recovery_action']
            and parsed.get('round') == allowance['recovery_round']
        ):
            matched_round_id = str(r['id'])
            break
    if matched_round_id is None:
        raise OperationRefusal('operation_allowance_invalid')
    if require_id and allowance.get('id') != f'recovery-round:{matched_round_id}':
        raise OperationRefusal('operation_allowance_invalid')
    return value, matched_round_id


def _authorizations(store: Store) -> list[JsonObject]:
    from .provider_infrastructure_recovery import CHECKPOINT_REASON, REASON, checkpoint_grant, validate_receipt

    records: list[JsonObject] = []
    consumed: set[str] = set()
    fields = {'version', 'reason', 'task_id', 'predecessor_operation', 'old_inputs_digest', 'new_inputs_digest', 'authority_digest', 'allowance', 'receipt_digest', 'claim_id'}
    ordinary_fields = {'id', 'task_id', 'stage', 'candidate_sha', 'budget_epoch', 'retry_event_id', 'queue_digest'}
    recovery_fields = {'id', 'task_id', 'stage', 'candidate_sha', 'recovery_round', 'recovery_action', 'retry_event_id', 'queue_digest'}
    checkpoint_fields = {'id', 'task_id', 'candidate_sha', 'approval_digest', 'original_operation', 'reserved_at', 'absolute_at'}
    checkpoint_lineages: set[str] = set()
    for row in store.conn.execute('SELECT payload FROM audit_events WHERE event_type=? ORDER BY rowid', (AUTH_EVENT,)):
        value = json.loads(row[0], object_pairs_hook=_unique)
        if not isinstance(value, dict) or set(value) != fields or type(value['version']) is not int or value['version'] != 1 or value['reason'] not in {'CANDIDATE_REPAIR', REASON, CHECKPOINT_REASON}:
            raise OperationRefusal('operation_authorization_invalid')
        if value['receipt_digest'] != _digest({key: val for key, val in value.items() if key != 'receipt_digest'}):
            raise OperationRefusal('operation_authorization_invalid')
        if not _text(value['task_id']) or any(not _hex(value[key]) for key in ('predecessor_operation', 'old_inputs_digest', 'new_inputs_digest', 'authority_digest')):
            raise OperationRefusal('operation_authorization_invalid')
        allowance = value['allowance']
        if not isinstance(allowance, dict):
            raise OperationRefusal('operation_allowance_invalid')
        if value['reason'] == CHECKPOINT_REASON:
            if (set(allowance) != checkpoint_fields or not _text(allowance['id']) or allowance['id'] in consumed
                    or not _hex(allowance['original_operation'])
                    or checkpoint_lineages & {allowance['original_operation'], value['predecessor_operation']}
                    or not _text(value['claim_id'])):
                raise OperationRefusal('operation_allowance_invalid')
            _validate_claim(store, value['claim_id'], str(value['task_id']), active=False)
            checkpoint_grant(store, value, allowance)
            consumed.add(allowance['id'])
            checkpoint_lineages.update((allowance['original_operation'], value['predecessor_operation']))
            records.append(value)
            continue
        if value['reason'] == REASON:
            if set(allowance) != {'id', 'task_id', 'candidate_sha', 'approval_digest'} or allowance['id'] in consumed:
                raise OperationRefusal('operation_allowance_invalid')
            validate_receipt(store, value, allowance)
            consumed.add(str(allowance['id']))
            records.append(value)
            continue
        if set(allowance) == ordinary_fields:
            original = store.conn.execute('SELECT * FROM task_remediations WHERE id=?', (allowance['id'],)).fetchone()
            if original is None or any(original[key] != val for key, val in allowance.items() if key != 'queue_digest'):
                raise OperationRefusal('operation_allowance_invalid')
            event = _repair_event(store, allowance)
        elif set(allowance) == recovery_fields:
            if not _text(value['claim_id']):
                raise OperationRefusal('operation_allowance_invalid')
            event, _round_id = _recovery_repair_event(store, allowance)
        else:
            raise OperationRefusal('operation_allowance_invalid')
        if _digest(event) != allowance['queue_digest'] or allowance['id'] in consumed or value['task_id'] != allowance['task_id']:
            raise OperationRefusal('operation_allowance_invalid')
        _validate_claim(store, value['claim_id'], str(value['task_id']), active=False)
        retry = store.conn.execute('SELECT * FROM retry_attempts WHERE retry_event_id=?', (allowance['retry_event_id'],)).fetchone()
        if retry is None or retry['task_id'] != value['task_id'] or retry['claim_id'] != value['claim_id'] or retry['kind'] != 'remediation':
            raise OperationRefusal('operation_allowance_invalid')
        consumed.add(str(allowance['id']))
        records.append(value)
    return records


def _infrastructure_recovery(store: Store, inputs: OperationInputs) -> bool:
    if inputs.role != 'IMPLEMENT' or inputs.authorization_digest is None or inputs.candidate_sha is not None:
        return False
    from .provider_infrastructure_recovery import REASON

    return any(row['receipt_digest'] == inputs.authorization_digest and row['reason'] == REASON
               for row in _authorizations(store))


def _checkpoint_dispatch(store: Store, inputs: OperationInputs) -> JsonObject | None:
    from .provider_infrastructure_recovery import CHECKPOINT_REASON, checkpoint_grant

    if inputs.role != 'IMPLEMENT' or inputs.authorization_digest is None or inputs.candidate_sha is not None:
        return None
    for receipt in _authorizations(store):
        if receipt['receipt_digest'] == inputs.authorization_digest and receipt['reason'] == CHECKPOINT_REASON:
            return {**checkpoint_grant(store, receipt, receipt['allowance']), 'absolute_at': receipt['allowance']['absolute_at']}
    return None


def _validate_authorized_transition(store: Store, value: JsonObject, records: list[JsonObject], *, rowid: int) -> None:
    current = _input(value['inputs'])
    if current.role in {'PLANNER', 'CHALLENGER'}:
        from .provider_planning_operations import validate_planning_transition
        validate_planning_transition(store, value, records)
        return
    if current.role in {'REVIEW_NORMAL', 'REVIEW_ADVERSE'}:
        from .provider_review_operations import validate_review_transition
        validate_review_transition(store, value, records)
        return
    matching = [r for r in _authorizations(store) if r['receipt_digest'] == current.authorization_digest]
    if len(matching) != 1:
        raise OperationRefusal('operation_input_authorization_required')
    receipt = matching[0]
    from .provider_infrastructure_recovery import CHECKPOINT_REASON, REASON, validate_checkpoint_transition, validate_transition
    if receipt['reason'] == CHECKPOINT_REASON:
        validate_checkpoint_transition(store, receipt, value, records, rowid)
        return
    if receipt['reason'] == REASON:
        validate_transition(store, receipt, value, records, rowid)
        return
    allowance = receipt['allowance']
    if not isinstance(allowance, dict) or receipt['task_id'] != current.task_id or allowance['task_id'] != current.task_id or allowance['candidate_sha'] != current.candidate_sha:
        raise OperationRefusal('operation_authorization_invalid')
    previous = [r for r in records if r['event'] == 'intent' and r['operation_digest'] == receipt['predecessor_operation']]
    if not previous:
        raise OperationRefusal('operation_authorization_invalid')
    old = _input(previous[-1]['inputs'])
    if (current.role != 'IMPLEMENT' or old.role != 'IMPLEMENT' or receipt['old_inputs_digest'] != _digest(previous[-1]['inputs'])
            or receipt['new_inputs_digest'] != _digest(_raw_inputs(current)) or receipt['authority_digest'] != _repair_authority(current)
            or replace(old, candidate_sha=current.candidate_sha, authorization_digest=None) != replace(current, authorization_digest=None)):
        raise OperationRefusal('operation_authorization_invalid')
    receipt_rowid, receipt_time = _auth_receipt_position(store, str(receipt['receipt_digest']))
    _repair_predecessor(
        store, previous[-1], current, records, before_time=receipt_time, max_rowid=receipt_rowid,
    )
    first = [r for r in records if r['event'] == 'intent' and r['operation_digest'] == value['operation_digest']]
    if not first and value['claim_id'] != receipt['claim_id']:
        raise OperationRefusal('operation_authorization_invalid')


def _auth_receipt_position(store: Store, receipt_digest: str) -> tuple[int, float]:
    for row in store.conn.execute('SELECT rowid, payload, created_at FROM audit_events WHERE event_type=? ORDER BY rowid', (AUTH_EVENT,)):
        data = json.loads(row['payload'])
        if isinstance(data, dict) and data.get('receipt_digest') == receipt_digest:
            return int(row['rowid']), float(row['created_at'])
    raise OperationRefusal('operation_authorization_invalid')


def _consumed_attempts(intents: list[JsonObject], records: list[JsonObject]) -> int:
    unstarted = {r['intent_digest'] for r in records if r['event'] == 'terminal' and r['status'] == 'NOT_STARTED'}
    return sum(intent['digest'] not in unstarted for intent in intents)


def cancel_unstarted(store: Store, receipt: DispatchIntent, *, result: str) -> None:
    """Refund a reservation only when the caller can prove no provider was launched."""
    with store.conn.atomic():
        history = _history(store)
        intent = _intent(history, receipt)
        if any(r.get('intent_digest') == receipt.intent_digest for r in history):
            raise OperationRefusal('operation_no_start_unproven')
        execution = store.conn.execute('SELECT * FROM executions WHERE id=?', (receipt.execution_id,)).fetchone()
        if execution['status'] != ExecutionStatus.RUNNING or execution['pid'] is not None:
            raise OperationRefusal('operation_no_start_unproven')
        store.finish_execution(receipt.execution_id, ExecutionStatus.FAILED, result=result, _operation_receipt_digest=receipt.intent_digest)
        value = _append(store, 'terminal', str(intent['task_id']), receipt.operation_digest, history,
                        intent_digest=receipt.intent_digest, status='NOT_STARTED', result=result, candidate_sha=execution['candidate_sha'])
        _validate_outcome(store, value, intent)


def may_terminalize_execution(store: Store, execution_id: str, receipt_digest: str | None) -> bool:
    """Other lifecycle cleanup cannot overwrite an operation's durable outcome."""
    history = _history(store)
    intents = [r for r in history if r['event'] == 'intent' and r['execution_id'] == execution_id]
    if not intents:
        if receipt_digest is not None:
            raise OperationRefusal('operation_intent_missing')
        return True
    intent = intents[0]
    if receipt_digest is None:
        return False
    if intent['digest'] != receipt_digest:
        raise OperationRefusal('operation_intent_mismatch')
    return not any(r['event'] == 'terminal' and r['intent_digest'] == receipt_digest for r in history)


def current_implementation_inputs(store: Store, project: object, task: str) -> OperationInputs | None:
    return _current_delivery_inputs(store, project, task, 'IMPLEMENT')


def current_review_inputs(store: Store, project: object, task: str, candidate: str, role: str) -> OperationInputs | None:
    if role not in {'REVIEW_NORMAL', 'REVIEW_ADVERSE'}:
        raise OperationRefusal('operation_role_invalid')
    inputs = _current_delivery_inputs(store, project, task, role)
    if inputs is not None and inputs.candidate_sha != candidate:
        raise OperationRefusal('operation_candidate_changed')
    return inputs
