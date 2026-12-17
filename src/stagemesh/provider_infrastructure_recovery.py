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


CHECKPOINT_REASON = 'PRESERVED_IMPLEMENTATION_CHECKPOINT'
CHECKPOINT_EVENT = 'provider.operation_checkpoint_approved'
CHECKPOINT_POLICY = 'ced81b9dfdb5eedaa755aeb8db7a95c9a24093c1'
CHECKPOINT_POLICY_PATH = 'docs/specs/caventra-delivery-authority-amendment-v7.md'


def _checkpoint_runtime() -> str:
    commit = _verified_runtime()
    facts = GitFacts(Path(runtime_evidence()['package_path']))
    try:
        policy = facts.blob_at(CHECKPOINT_POLICY, CHECKPOINT_POLICY_PATH)
        if policy and facts.blob_at(commit, CHECKPOINT_POLICY_PATH) == policy and facts.is_ancestor(CHECKPOINT_POLICY, commit):
            return commit
    except (GitError, OSError) as exc:
        raise OperationRefusal('checkpoint_runtime_unverified') from exc
    raise OperationRefusal('checkpoint_runtime_unverified')


def _checkpoint_predecessor(
    store: Store, inputs: OperationInputs, history: list[JsonObject], successor: JsonObject,
) -> tuple[JsonObject, JsonObject]:
    from .provider_operations import _authorizations

    receipts = [row for row in _authorizations(store)
                if row['reason'] == REASON and row['predecessor_operation'] == inputs.operation_digest
                and row['receipt_digest'] == _input(successor['inputs']).authorization_digest]
    predecessors = [row for row in history if row['event'] == 'intent'
                    and row['operation_digest'] == successor['operation_digest']]
    if len(receipts) != 1 or len(predecessors) != 1 or predecessors[0] != successor:
        raise OperationRefusal('checkpoint_successor_unverified')
    terminals = [row for row in history if row['event'] == 'terminal' and row['intent_digest'] == successor['digest']]
    processes = [row for row in history if row['event'] == 'process' and row['intent_digest'] == successor['digest']]
    if len(terminals) != 1 or len(processes) != 1:
        raise OperationRefusal('checkpoint_timeout_unverified')
    terminal = terminals[0]
    if (terminal['status'] != ExecutionStatus.FAILED or terminal['result'] != 'provider_timeout'
            or terminal['candidate_sha'] is not None or _raw_inputs(_input(successor['inputs'])) != _raw_inputs(inputs)):
        raise OperationRefusal('checkpoint_timeout_unverified')
    return receipts[0], terminal


def _checkpoint_cleanup(
    store: Store, task: str, terminal: JsonObject, sha: str, base: str, ref: str, *, approved_at: int | None = None,
) -> list[JsonObject]:
    from .workspaces import _task_key

    terminal_row = store.conn.execute(
        "SELECT rowid FROM audit_events WHERE event_type=? AND json_extract(payload,'$.digest')=?",
        (EVENT, terminal['digest']),
    ).fetchall()
    if len(terminal_row) != 1:
        raise OperationRefusal('checkpoint_timeout_unverified')
    cleanup: list[JsonObject] = []
    for row in store.conn.execute(
        "SELECT rowid,id,event_type,payload FROM audit_events WHERE rowid>? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END,'$.task_id')=? "
        "AND event_type IN (?,?,?) ORDER BY rowid", (terminal_row[0][0], task, EVENT, 'autonomy.decision', 'task.status_changed'),
    ):
        if row['event_type'] != 'autonomy.decision' or (approved_at is not None and row['rowid'] >= approved_at):
            break
        item = json.loads(row['payload'], object_pairs_hook=_unique)
        if item.get('condition') != 'DESTRUCTIVE_GIT_OPERATION_REQUESTED':
            continue
        observed, detail = item.get('observed', {}), item.get('detail', {})
        accepted = (
            item.get('action') == 'PRESERVE_THEN_PROCEED' and item.get('policy') == 'recovery/v1'
            and item.get('shas') == {'target': sha}
            and observed.get('ref') == f'refs/stagemesh/worktrees/{_task_key(task)}'
            and observed.get('reason') == "discard a failed provider's partial edits only after preserving them"
            and detail.get('preserved_ref') == ref and detail.get('reset_target') == base
            and detail.get('destructive_operation_executed') is True
        )
        if not accepted:
            raise OperationRefusal('checkpoint_cleanup_unverified')
        cleanup.append({'id': row['id'], 'operation': observed.get('operation'), 'digest': _digest(item)})
        if len(cleanup) == 2:
            break
    if [item['operation'] for item in cleanup] != ['RESET_HARD', 'CLEAN']:
        raise OperationRefusal('checkpoint_cleanup_unverified')
    return cleanup


def _checkpoint_source(store: Store, project: Path, inputs: OperationInputs, sha: str) -> tuple[str, list[str], list[str]]:
    from .contracts import bound_contract_from_record
    from .workspaces import _task_key

    if not _hex(sha, (40, 64)):
        raise OperationRefusal('checkpoint_source_invalid')
    row = store.task_contract(inputs.task_id)
    if row is None:
        raise OperationRefusal('operation_contract_missing')
    bound = bound_contract_from_record(dict(row))
    if store.task_baseline(inputs.task_id) != inputs.baseline_sha or bound.baseline_sha != inputs.baseline_sha or bound.digest != inputs.contract_digest:
        raise OperationRefusal('checkpoint_baseline_changed')
    contract = bound.contract
    manifest = sorted(contract.allowed_files)
    if (not manifest or len(set(manifest)) != len(manifest) or contract.allowed_generated_files
            or contract.approved_scope_expansions or any(any(ch in path for ch in '*?[') for path in manifest)):
        raise OperationRefusal('checkpoint_manifest_invalid')
    ref = f'refs/stagemesh/preserved/{_task_key(inputs.task_id)}/{sha[:12]}'
    facts = GitFacts(project)
    try:
        parent = facts.git.run('rev-list', '--parents', '-n', '1', sha).stdout.split()
        changed = facts.git.run('diff', '--no-renames', '--name-only', '-z', inputs.baseline_sha, sha).stdout
        paths = sorted(filter(None, changed.split('\0')))
        if facts.resolve(ref) != sha or parent != [sha, inputs.baseline_sha] or not paths or not set(paths) <= set(manifest):
            raise OperationRefusal('checkpoint_source_invalid')
        tree = facts.git.run('--literal-pathspecs', 'ls-tree', '-rz', sha, '--', *paths).stdout
        if any(not entry.startswith(('100644 blob ', '100755 blob ')) for entry in tree.split('\0') if entry):
            raise OperationRefusal('checkpoint_source_invalid')
    except (GitError, OSError) as exc:
        raise OperationRefusal('checkpoint_source_invalid') from exc
    return ref, manifest, paths


def _checkpoint_body(
    store: Store, project: Path, inputs: OperationInputs, history: list[JsonObject],
    successor: JsonObject, sha: str, seconds: int, inactivity: int, remaining_work: str,
    *, approved_at: int | None = None,
) -> JsonObject:
    try:
        valid_budget = type(seconds) is int and type(inactivity) is int and 0 < inactivity < seconds and math.isfinite(seconds)
    except OverflowError:
        valid_budget = False
    if not valid_budget:
        raise OperationRefusal('checkpoint_budget_invalid')
    if not remaining_work.strip() or len(remaining_work) > 4000:
        raise OperationRefusal('checkpoint_remaining_work_invalid')
    authority = load_config(project).approval_authority
    if authority is None:
        raise OperationRefusal('operation_approval_not_current')
    receipt, terminal = _checkpoint_predecessor(store, inputs, history, successor)
    ref, files, paths = _checkpoint_source(store, project, inputs, sha)
    return {
        'version': 1, 'reason': CHECKPOINT_REASON, 'task_id': inputs.task_id,
        'original_operation': inputs.operation_digest, 'predecessor_operation': successor['operation_digest'],
        'predecessor_intent': successor['digest'], 'execution_id': successor['execution_id'],
        'terminal_digest': terminal['digest'], 'recovery_receipt': receipt['receipt_digest'],
        'recovery_grant': receipt['allowance']['approval_digest'], 'inputs_digest': _digest(_raw_inputs(inputs)),
        'authority_digest': authority.digest, 'runtime_sha': _checkpoint_runtime(), 'policy_sha': CHECKPOINT_POLICY,
        'checkpoint': sha, 'preserved_ref': ref, 'manifest': files, 'checkpoint_paths': paths,
        'cleanup_receipts': _checkpoint_cleanup(store, inputs.task_id, terminal, sha, inputs.baseline_sha, ref, approved_at=approved_at),
        'seconds': seconds, 'inactivity': inactivity, 'remaining_work': remaining_work.strip(),
    }


def _checkpoint_approvals(store: Store, task: str) -> list[JsonObject]:
    matches = []
    for row in store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type=? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END,'$.task_id')=? ORDER BY rowid",
        (CHECKPOINT_EVENT, task),
    ):
        value = json.loads(row['payload'], object_pairs_hook=_unique)
        if (value.get('reason') != CHECKPOINT_REASON or value.get('version') != 1
                or value.get('approval_digest') != _digest({k: v for k, v in value.items() if k != 'approval_digest'})):
            raise OperationRefusal('checkpoint_approval_invalid')
        matches.append(value)
    return matches


def _checkpoint_approval_position(store: Store, digest: str) -> int:
    rows = store.conn.execute(
        "SELECT rowid FROM audit_events WHERE event_type=? AND json_extract(payload,'$.approval_digest')=?",
        (CHECKPOINT_EVENT, digest),
    ).fetchall()
    if len(rows) != 1:
        raise OperationRefusal('checkpoint_approval_invalid')
    return int(rows[0][0])


def authorize_checkpoint(
    store: Store, project: Path, task: str, sha: str, seconds: int, inactivity: int,
    remaining_work: str, expected_digest: str | None,
) -> JsonObject:
    if os.environ.get(PROVIDER_PROCESS_ENV):
        raise OperationRefusal('operator_decision')
    with store.conn.atomic() if expected_digest is not None else nullcontext():
        inputs = _live_inputs(store, project, task, None)
        history = _history(store)
        matching = [item for item in history if item['event'] == 'intent' and _input(item['inputs']).scope == inputs.scope]
        if not matching:
            raise OperationRefusal('checkpoint_successor_unverified')
        body = _checkpoint_body(store, project, inputs, history, matching[-1], sha, seconds, inactivity, remaining_work)
        body['approval_digest'] = _digest(body)
        existing = _checkpoint_approvals(store, task)
        if existing and existing != [body]:
            raise OperationRefusal('checkpoint_approval_already_recorded')
        if expected_digest is not None:
            if expected_digest != body['approval_digest']:
                raise OperationRefusal('checkpoint_approval_digest_mismatch')
            if not existing:
                store.conn.execute('INSERT INTO audit_events VALUES (?,?,?,?)',
                    (str(uuid.uuid4()), CHECKPOINT_EVENT, json.dumps(body, sort_keys=True), time.time()))
    return {**body, 'recorded': expected_digest is not None}


def consume_checkpoint(
    store: Store, inputs: OperationInputs, claim_id: str | None, history: list[JsonObject],
    successor: JsonObject, *, window_at: float | None, hard_seconds: float | None,
) -> OperationInputs | None:
    from .exact_delivery import project_root
    from .execution import STOP_CLEANUP_SECONDS
    from .provider_operations import _authorizations

    approved = _checkpoint_approvals(store, inputs.task_id)
    if not approved:
        return None
    if len(approved) != 1 or not store.conn.in_transaction:
        raise OperationRefusal('checkpoint_approval_invalid')
    grant = approved[0]
    lineage = {inputs.operation_digest, successor['operation_digest'], grant['original_operation'], grant['predecessor_operation']}
    for receipt in _authorizations(store):
        if receipt['reason'] != CHECKPOINT_REASON:
            continue
        if _input(successor['inputs']).authorization_digest == receipt['receipt_digest']:
            return None  # Existing reservation and terminal checks govern replay.
        if lineage & {receipt['allowance']['original_operation'], receipt['predecessor_operation']}:
            raise OperationRefusal('operation_exhausted')
    if not claim_id:
        raise OperationRefusal('checkpoint_approval_invalid')
    project = project_root(store)
    if project is None or _live_inputs(store, project, inputs.task_id, claim_id) != inputs:
        raise OperationRefusal('checkpoint_approval_changed')
    body = _checkpoint_body(store, project, inputs, history, successor, str(grant['checkpoint']),
                            grant['seconds'], grant['inactivity'], str(grant['remaining_work']),
                            approved_at=_checkpoint_approval_position(store, grant['approval_digest']))
    if grant != dict(body, approval_digest=_digest(body)):
        raise OperationRefusal('checkpoint_approval_changed')
    now = time.time()
    if window_at is None or not math.isfinite(window_at):
        raise OperationRefusal('checkpoint_window_required')
    absolute = min(now + grant['seconds'], window_at - STOP_CLEANUP_SECONDS)
    if hard_seconds is not None:
        if not math.isfinite(hard_seconds) or hard_seconds <= 0:
            raise OperationRefusal('checkpoint_budget_invalid')
        absolute = min(absolute, now + hard_seconds)
    if absolute <= now:
        raise OperationRefusal('checkpoint_window_expired')
    allowance = {
        'id': 'checkpoint:' + grant['approval_digest'], 'task_id': inputs.task_id, 'candidate_sha': None,
        'approval_digest': grant['approval_digest'], 'original_operation': inputs.operation_digest,
        'reserved_at': now, 'absolute_at': absolute,
    }
    receipt: JsonObject = {
        'version': 1, 'reason': CHECKPOINT_REASON, 'task_id': inputs.task_id, 'claim_id': claim_id,
        'predecessor_operation': successor['operation_digest'], 'old_inputs_digest': _digest(successor['inputs']),
        'new_inputs_digest': _digest(_raw_inputs(inputs)), 'authority_digest': grant['authority_digest'],
        'allowance': allowance,
    }
    receipt['receipt_digest'] = _digest(receipt)
    store.conn.execute('INSERT INTO audit_events VALUES (?,?,?,?)',
        (str(uuid.uuid4()), AUTH_EVENT, json.dumps(receipt, sort_keys=True), now))
    return replace(inputs, authorization_digest=str(receipt['receipt_digest']))


def checkpoint_grant(store: Store, receipt: JsonObject, allowance: JsonObject) -> JsonObject:
    approvals = _checkpoint_approvals(store, str(receipt['task_id']))
    if len(approvals) != 1:
        raise OperationRefusal('checkpoint_approval_invalid')
    grant = approvals[0]
    reserved, absolute = allowance['reserved_at'], allowance['absolute_at']
    if (allowance['id'] != 'checkpoint:' + grant['approval_digest'] or allowance['candidate_sha'] is not None
            or allowance['approval_digest'] != grant['approval_digest'] or allowance['task_id'] != grant['task_id']
            or allowance['original_operation'] != grant['original_operation']
            or receipt['predecessor_operation'] != grant['predecessor_operation']
            or receipt['new_inputs_digest'] != grant['inputs_digest'] or receipt['authority_digest'] != grant['authority_digest']
            or any(type(value) not in (int, float) or not math.isfinite(value) for value in (reserved, absolute))
            or not reserved < absolute <= reserved + grant['seconds']):
        raise OperationRefusal('checkpoint_approval_invalid')
    return grant


def validate_checkpoint_transition(
    store: Store, receipt: JsonObject, value: JsonObject, history: list[JsonObject], rowid: int,
) -> None:
    from .provider_operations import _auth_receipt_position

    grant = checkpoint_grant(store, receipt, receipt['allowance'])
    approved_at = _checkpoint_approval_position(store, grant['approval_digest'])
    sequence, at = _auth_receipt_position(store, str(receipt['receipt_digest']))
    inputs = replace(_input(value['inputs']), authorization_digest=None)
    previous = next((item for item in reversed(history)
                     if item['event'] == 'intent' and _input(item['inputs']).scope == inputs.scope), None)
    if previous is None or previous['digest'] != grant['predecessor_intent'] or not approved_at < sequence < rowid:
        raise OperationRefusal('checkpoint_transition_invalid')
    v6, terminal = _checkpoint_predecessor(store, inputs, history, previous)
    if (value['attempt'] != 1 or value['claim_id'] != receipt['claim_id'] or at != receipt['allowance']['reserved_at']
            or inputs.operation_digest != grant['original_operation'] or receipt['old_inputs_digest'] != _digest(previous['inputs'])
            or v6['receipt_digest'] != grant['recovery_receipt'] or terminal['digest'] != grant['terminal_digest']):
        raise OperationRefusal('checkpoint_transition_invalid')
    cleanup = _checkpoint_cleanup(store, inputs.task_id, terminal, str(grant['checkpoint']), inputs.baseline_sha,
                                  str(grant['preserved_ref']), approved_at=approved_at)
    if cleanup != grant['cleanup_receipts']:
        raise OperationRefusal('checkpoint_transition_invalid')


def checkpoint_requires_draft(store: Store, task: str) -> bool:
    if not _checkpoint_approvals(store, task):
        return False
    from .provider_operations import _authorizations

    return any(row['task_id'] == task and row['reason'] == CHECKPOINT_REASON for row in _authorizations(store))
