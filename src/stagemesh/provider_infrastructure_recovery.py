"""Single-use SM-CAV-008 recovery for the verified provider startup lookup defect."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import uuid
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

from .autonomy.gitfacts import GitFacts
from .config import load_config
from .domain import ExecutionStatus, Stage, TaskStatus
from .spec_planning import PROVIDER_PROCESS_ENV
from .git import GitError
from .persistence import Store
from .provider_operations import (
    AUTH_EVENT, EVENT, JsonObject, OperationInputs, OperationRefusal, _digest,
    _hex, _history, _input, _raw_inputs, _unique, current_implementation_inputs,
    recovery_problem,
)
from .runtime_info import runtime_evidence

REASON = 'CORRECTED_INFRASTRUCTURE_FAILURE'
APPROVAL_EVENT = 'provider.operation_recovery_approved'
POLICY_REVISION = 'd5a48b3d843e4853536563495a6f0a38c7afe426'
POLICY_PATH = 'docs/specs/caventra-delivery-authority-amendment-v6.md'
CORRECTION = '7498a417b34681e23f16d59d2974f7a064e2a7de'
CORRECTION_PATH = 'src/stagemesh/migrations.py'
CORRECTION_BLOB = 'fee97cd504d81657554c47a2910f6436300158ec'
REGRESSION_RECEIPT = '9111ad0e2d82d793da3a10efea38524148ef4a90008986931d5b5dc8b2adbafc'
CORRECTION_REVIEW = '62ad3fab31326a833c96563eb0ed83beaf8a33d56ebbf9c4a99b519f17f61f54'
WINDOWS_EPOCH_SECONDS = 11_644_473_600


def _verified_evidence_directory(path: Path) -> str:
    try:
        root = path.resolve(strict=True)
        for name, expected in (('audit-index-stdin-control.out.log', REGRESSION_RECEIPT),
                               ('review-audit-index.out.log', CORRECTION_REVIEW)):
            receipt = (root / name).resolve(strict=True)
            if receipt.parent != root or not receipt.is_file():
                raise OperationRefusal('infrastructure_recovery_evidence_unverified')
            with receipt.open('rb') as source:
                data = source.read(65_537)
            if len(data) > 65_536 or hashlib.sha256(data).hexdigest() != expected:
                raise OperationRefusal('infrastructure_recovery_evidence_unverified')
    except OSError as exc:
        raise OperationRefusal('infrastructure_recovery_evidence_unverified') from exc
    return str(root)


def _verified_runtime() -> str:
    snapshot = runtime_evidence()
    provenance = snapshot['provenance']
    commit = provenance['source_commit']
    if (provenance['kind'] != 'source_checkout' or provenance['status'] != 'VERIFIED'
            or provenance['source_dirty'] is not False or not _hex(commit, (40, 64))):
        raise OperationRefusal('infrastructure_recovery_source_unverified')
    facts = GitFacts(Path(snapshot['package_path']))
    try:
        policy = facts.blob_at(POLICY_REVISION, POLICY_PATH)
        verified = (
            policy is not None and policy == facts.blob_at(commit, POLICY_PATH)
            and facts.is_ancestor(POLICY_REVISION, commit)
            and facts.is_ancestor(CORRECTION, commit)
            and facts.blob_at(commit, CORRECTION_PATH) == CORRECTION_BLOB
        )
    except (GitError, OSError) as exc:
        raise OperationRefusal('infrastructure_recovery_source_unverified') from exc
    if not verified:
        raise OperationRefusal('infrastructure_recovery_source_unverified')
    return str(commit)


def _attempt_proof(store: Store, attempt: JsonObject, history: list[JsonObject]) -> JsonObject | None:
    terminals = [row for row in history if row.get('intent_digest') == attempt['digest'] and row['event'] == 'terminal']
    if len(terminals) != 1 or terminals[0]['status'] != ExecutionStatus.FAILED or terminals[0]['candidate_sha'] is not None:
        raise OperationRefusal('infrastructure_recovery_terminal_unproven')
    terminal = terminals[0]
    if terminal['result'] != 'implementation_failure':
        return None

    processes = [row for row in history if row['event'] == 'process' and row['intent_digest'] == attempt['digest']]
    if len(processes) != 1:
        return None
    process = processes[0]
    # Windows process identities retain FILETIME ticks. Keep the original receipt and
    # compare the timestamp of its durable binding to the provider's first-input deadline.
    ticks = process['process_create_time']
    if type(ticks) not in (int, float) or not math.isfinite(ticks) or not 1e17 <= ticks < 2e17:
        return None
    bound = store.conn.execute(
        "SELECT created_at FROM audit_events WHERE event_type=? AND json_extract(payload,'$.digest')=?",
        (EVENT, process['digest']),
    ).fetchall()
    if len(bound) != 1 or float(bound[0][0]) - (float(ticks) / 10_000_000 - WINDOWS_EPOCH_SECONDS) < 3:
        return None
    failures = []
    for row in store.task_audit_events('task.implementation_unsuccessful', str(attempt['task_id'])):
        payload = json.loads(row['payload'], object_pairs_hook=_unique)
        if payload.get('execution_id') == attempt['execution_id']:
            failures.append(payload)
    if len(failures) != 1:
        return None
    failure = failures[0]
    output = failure.get('provider_output')
    if (failure.get('reason') != terminal['result'] or failure.get('candidate_sha') is not None
            or not isinstance(output, str) or 'no stdin data received in 3s' not in output.lower()
            or 'input must be provided either through stdin or as a prompt argument' not in output.lower()):
        return None
    return dict(execution_id=attempt['execution_id'], terminal_digest=terminal['digest'],
                process_digest=process['digest'], diagnostic_digest=_digest(failure))


def _predecessor_proof(store: Store, inputs: OperationInputs, history: list[JsonObject]) -> JsonObject:
    if inputs.role != 'IMPLEMENT' or inputs.candidate_sha is not None or inputs.authorization_digest is not None:
        raise OperationRefusal('infrastructure_recovery_scope_invalid')
    intents = [row for row in history if row['event'] == 'intent' and row['operation_digest'] == inputs.operation_digest]
    if not intents:
        raise OperationRefusal('operation_exhausted')
    failed = []
    previous_snapshot = intents[0]['candidate_ids']
    for intent in intents:
        terminals = [row for row in history if row['event'] == 'terminal' and row['intent_digest'] == intent['digest']]
        if len(terminals) != 1 or intent['candidate_ids'] != previous_snapshot:
            raise OperationRefusal('infrastructure_recovery_terminal_unproven')
        if terminals[0]['status'] != 'NOT_STARTED':
            failed.append(intent)
    if len(failed) != 2:
        raise OperationRefusal('operation_exhausted')
    proofs = [proof for intent in failed if (proof := _attempt_proof(store, intent, history)) is not None]
    if not proofs:
        raise OperationRefusal('infrastructure_recovery_evidence_unproven')
    return dict(**proofs[0], correction_sha=CORRECTION, correction_blob=CORRECTION_BLOB,
                regression_receipt=REGRESSION_RECEIPT, correction_review=CORRECTION_REVIEW)


def _live_inputs(store: Store, project: Path, task: str, claim_id: str | None) -> OperationInputs:
    from .exact_delivery import project_root
    from .recovery import _candidate_superseded
    from .workspaces import task_workspace

    task_row = store.get_task(task)
    if task_row is None or task_row['stage'] != Stage.IMPLEMENT:
        raise OperationRefusal('infrastructure_recovery_stage_invalid')
    if project_root(store) != project.resolve():
        raise OperationRefusal('operation_project_invalid')
    other_claims = {row[0] for row in store.conn.execute(
        'SELECT id FROM claims WHERE task_id=? AND active=1', (task,),
    )}
    if other_claims != ({claim_id} if claim_id is not None else set()) or store.active_execution_kinds(task):
        raise OperationRefusal('infrastructure_recovery_owner_active')
    status = TaskStatus.OPEN if claim_id is None else TaskStatus.CLAIMED
    if task_row['status'] != status:
        raise OperationRefusal('infrastructure_recovery_stage_invalid')
    if problem := recovery_problem(store, task_id=task):
        raise OperationRefusal(problem)
    inputs = current_implementation_inputs(store, project, task)
    if inputs is None or not all((inputs.plan_digest, inputs.challenge_digest, inputs.approval_digest)):
        raise OperationRefusal('operation_approval_not_current')
    candidates = store.conn.execute('SELECT sha FROM candidates WHERE task_id=?', (task,))
    if inputs.candidate_sha is not None or any(not _candidate_superseded(store, task, str(row['sha'])) for row in candidates):
        raise OperationRefusal('operation_candidate_recorded')
    try:
        worktree = task_workspace(project, task)
        facts = GitFacts(worktree)
        clean = (worktree / '.git').exists() and facts.resolve('HEAD') == inputs.baseline_sha
        if clean:
            clean = not facts.git.run('status', '--porcelain=v1', '--untracked-files=normal').stdout.strip()
    except (GitError, OSError) as exc:
        raise OperationRefusal('infrastructure_recovery_worktree_unverified') from exc
    if not clean:
        raise OperationRefusal('infrastructure_recovery_worktree_unverified')
    return inputs


def _approval_body(store: Store, project: Path, inputs: OperationInputs, history: list[JsonObject],
                   evidence_dir: Path) -> JsonObject:
    authority = load_config(project).approval_authority
    if authority is None:
        raise OperationRefusal('operation_approval_not_current')
    return dict(version=1, reason=REASON, task_id=inputs.task_id, predecessor_operation=inputs.operation_digest,
                inputs_digest=_digest(_raw_inputs(inputs)), authority_digest=authority.digest,
                runtime_sha=_verified_runtime(), policy_sha=POLICY_REVISION,
                evidence_dir=_verified_evidence_directory(evidence_dir), proof=_predecessor_proof(store, inputs, history))


_APPROVAL_FIELDS = {
    'version', 'reason', 'task_id', 'predecessor_operation', 'inputs_digest', 'authority_digest',
    'runtime_sha', 'policy_sha', 'evidence_dir', 'proof', 'approval_digest',
}


def _approval_scope(value: JsonObject) -> JsonObject:
    varying = {'version', 'runtime_sha', 'approval_digest', 'supersedes'}
    return {key: item for key, item in value.items() if key not in varying}


def _valid_replacement(previous: JsonObject | None, value: JsonObject) -> bool:
    return (previous is not None and previous['version'] == 1
            and value['supersedes'] == previous['approval_digest']
            and value['runtime_sha'] != previous['runtime_sha']
            and _approval_scope(value) == _approval_scope(previous))


def approvals(store: Store, task: str) -> list[JsonObject]:
    rows: list[JsonObject] = []
    latest: dict[str, JsonObject] = {}
    for row in store.task_audit_events(APPROVAL_EVENT, task):
        value = json.loads(row['payload'], object_pairs_hook=_unique)
        if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] not in (1, 2):
            raise OperationRefusal('infrastructure_recovery_approval_invalid')
        version = value['version']
        fields = _APPROVAL_FIELDS if version == 1 else _APPROVAL_FIELDS | {'supersedes'}
        if set(value) != fields:
            raise OperationRefusal('infrastructure_recovery_approval_invalid')
        body = {key: item for key, item in value.items() if key != 'approval_digest'}
        if (value['task_id'] != task or value['reason'] != REASON or value['policy_sha'] != POLICY_REVISION
                or not _hex(value['runtime_sha'], (40, 64))
                or not isinstance(value['evidence_dir'], str) or not Path(value['evidence_dir']).is_absolute()
                or any(not _hex(value[key]) for key in ('predecessor_operation', 'inputs_digest', 'authority_digest'))
                or value['approval_digest'] != _digest(body)):
            raise OperationRefusal('infrastructure_recovery_approval_invalid')
        predecessor = str(value['predecessor_operation'])
        previous = latest.get(predecessor)
        if (version == 1 and previous is not None) or (version == 2 and not _valid_replacement(previous, value)):
            raise OperationRefusal('infrastructure_recovery_approval_invalid')
        latest[predecessor] = dict(value)
        rows.append(latest[predecessor])
    return rows


def _replacement_body(store: Store, body: JsonObject, existing: list[JsonObject], prior_digest: str) -> JsonObject:
    from .provider_operations import _authorizations

    original = existing[0] if existing else None
    replacement = dict(body, version=2, supersedes=prior_digest)
    if not _valid_replacement(original, replacement):
        raise OperationRefusal('infrastructure_recovery_replacement_invalid')
    assert original is not None
    if any(row['reason'] == REASON and row['predecessor_operation'] == body['predecessor_operation']
           for row in _authorizations(store)):
        raise OperationRefusal('infrastructure_recovery_already_used')
    facts = GitFacts(Path(__file__).resolve().parent)
    if not facts.is_ancestor(str(original['runtime_sha']), str(body['runtime_sha'])):
        raise OperationRefusal('infrastructure_recovery_replacement_invalid')
    return replacement


def authorize(store: Store, project: Path, task: str, evidence_dir: Path, expected_digest: str | None,
              *, supersede: str | None = None) -> JsonObject:
    """Preview the exact owner decision. Record only a matching explicit operator approval."""
    if os.environ.get(PROVIDER_PROCESS_ENV):
        raise OperationRefusal('operator_decision')
    with (nullcontext() if expected_digest is None else store.conn.atomic()):
        inputs = _live_inputs(store, project, task, None)
        history = _history(store)
        latest = next((row for row in reversed(history) if row['event'] == 'intent'
                       and _input(row['inputs']).scope == inputs.scope), None)
        if latest is not None and latest['operation_digest'] != inputs.operation_digest:
            raise OperationRefusal('infrastructure_recovery_scope_invalid')
        body = _approval_body(store, project, inputs, history, evidence_dir)
        existing = [item for item in approvals(store, task) if item['predecessor_operation'] == inputs.operation_digest]
        if supersede is not None:
            body = _replacement_body(store, body, existing, supersede)
        digest = _digest(body)
        approval = dict(**body, approval_digest=digest)
        current = existing[-1] if existing else None
        if current is not None and current != approval and (supersede is None or current['approval_digest'] != supersede):
            raise OperationRefusal('infrastructure_recovery_approval_changed')
        if expected_digest is None:
            return dict(**approval, recorded=False)
        if expected_digest != digest:
            raise OperationRefusal('infrastructure_recovery_approval_changed')
        if current != approval:
            store.add_audit_event(APPROVAL_EVENT, approval)
        return dict(**approval, recorded=True)


def consume(store: Store, inputs: OperationInputs, claim_id: str | None, history: list[JsonObject]) -> OperationInputs:
    """Consume a matching owner approval in the same Store transaction as the first intent."""
    matching = [item for item in approvals(store, inputs.task_id) if item['predecessor_operation'] == inputs.operation_digest]
    if not matching:
        return inputs
    from .exact_delivery import project_root
    from .provider_operations import _authorizations

    if not store.conn.in_transaction:
        raise OperationRefusal('infrastructure_recovery_transaction_required')
    if any(row['reason'] == REASON and row['predecessor_operation'] == inputs.operation_digest
           for row in _authorizations(store)):
        raise OperationRefusal('infrastructure_recovery_already_used')
    index_columns = [row['name'] for row in store.conn.execute('PRAGMA index_info(audit_events_by_type)')]
    if index_columns != ['event_type']:
        raise OperationRefusal('infrastructure_recovery_correction_not_active')

    project = project_root(store)
    if project is None or _live_inputs(store, project, inputs.task_id, claim_id) != inputs:
        raise OperationRefusal('infrastructure_recovery_approval_changed')
    approval = matching[-1]
    body = _approval_body(store, project, inputs, history, Path(str(approval['evidence_dir'])))
    if approval['version'] == 2:
        body = dict(body, version=2, supersedes=approval['supersedes'])
    if approval != dict(**body, approval_digest=_digest(body)):
        raise OperationRefusal('infrastructure_recovery_approval_changed')
    allowance = dict(id='infrastructure-recovery:' + str(approval['approval_digest']),
                     task_id=inputs.task_id, candidate_sha=None, approval_digest=approval['approval_digest'])
    receipt: JsonObject = dict(version=1, reason=REASON, task_id=inputs.task_id, claim_id=claim_id,
        predecessor_operation=inputs.operation_digest, old_inputs_digest=_digest(_raw_inputs(inputs)),
        new_inputs_digest=_digest(_raw_inputs(inputs)), authority_digest=approval['authority_digest'], allowance=allowance)
    receipt['receipt_digest'] = _digest(receipt)
    store.conn.execute('INSERT INTO audit_events VALUES (?,?,?,?)',
                       (str(uuid.uuid4()), AUTH_EVENT, json.dumps(receipt, sort_keys=True), time.time()))
    return replace(inputs, authorization_digest=str(receipt['receipt_digest']))


def validate_receipt(store: Store, receipt: JsonObject, allowance: JsonObject) -> None:
    matches = [row for row in approvals(store, str(receipt['task_id']))
               if row['predecessor_operation'] == receipt['predecessor_operation']]
    if not matches or matches[-1]['approval_digest'] != allowance['approval_digest']:
        raise OperationRefusal('infrastructure_recovery_approval_invalid')
    approval = matches[-1]
    if (allowance['candidate_sha'] is not None or allowance['task_id'] != receipt['task_id']
            or allowance['id'] != 'infrastructure-recovery:' + str(approval['approval_digest'])
            or receipt['predecessor_operation'] != approval['predecessor_operation']
            or receipt['old_inputs_digest'] != approval['inputs_digest']
            or receipt['new_inputs_digest'] != approval['inputs_digest']
            or receipt['authority_digest'] != approval['authority_digest']):
        raise OperationRefusal('infrastructure_recovery_approval_invalid')


def validate_transition(store: Store, receipt: JsonObject, value: JsonObject, history: list[JsonObject], rowid: int) -> None:
    from .provider_operations import _auth_receipt_position

    inputs = _input(value['inputs'])
    original = replace(inputs, authorization_digest=None)
    matching = [row for row in approvals(store, inputs.task_id) if row['predecessor_operation'] == original.operation_digest]
    if not matching:
        raise OperationRefusal('infrastructure_recovery_approval_invalid')
    approval = matching[-1]
    sequence, _ = _auth_receipt_position(store, str(receipt['receipt_digest']))
    approved_rows = store.conn.execute(
        "SELECT rowid FROM audit_events WHERE event_type=? AND json_extract(payload,'$.approval_digest')=?",
        (APPROVAL_EVENT, approval['approval_digest']),
    ).fetchall()
    if (value['attempt'] != 1 or value['claim_id'] != receipt['claim_id']
            or len(approved_rows) != 1 or not int(approved_rows[0][0]) < sequence < rowid
            or receipt['predecessor_operation'] != original.operation_digest
            or approval['proof'] != _predecessor_proof(store, original, history)):
        raise OperationRefusal('infrastructure_recovery_transition_invalid')
