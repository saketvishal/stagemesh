"""Frozen publication authority for workload-governed external delivery."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .audit import record_audit
from .persistence import Store
from .spec_planning import ApprovalAuthority
from .workload_preflight import DEFAULT_SNAPSHOT, workload_selection_recorded

POLICY_EVENT = "delivery.policy_frozen"
DIVERGED_EVENT = "delivery.head_diverged"


class ExactDeliveryError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@contextmanager
def receipt_transaction(store: Store) -> Iterator[None]:
    """Serialize receipt validation and append, never external hosting calls."""
    if store.conn.in_transaction:
        raise ExactDeliveryError("delivery_authority_not_committed")
    with store.conn:
        store.conn.execute("BEGIN IMMEDIATE")
        yield


def digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def project_root(store: Store, project: Path | None = None) -> Path | None:
    if project is not None:
        return Path(project).resolve()
    path = Path(store.db_path).resolve()
    return path.parent.parent if path.parent.name == ".stagemesh" else None


def _events(store: Store, event: str, task: str, candidate: str | None = None) -> Iterator[dict[str, object]]:
    rows = store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type=? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? ORDER BY rowid",
        (event, task),
    )
    for row in rows:
        value = json.loads(row["payload"], object_pairs_hook=_unique_object)
        if not isinstance(value, dict):
            raise ExactDeliveryError("delivery_receipt_invalid")
        if candidate is not None and not _sha(value.get("candidate_sha")):
            raise ExactDeliveryError("delivery_receipt_candidate_invalid")
        if candidate is None or value.get("candidate_sha") == candidate:
            yield value


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ExactDeliveryError("delivery_receipt_duplicate_key")
        result[key] = value
    return result


def required(store: Store, task: str, project: Path | None = None) -> bool:
    root = project_root(store, project)
    history = store.conn.execute(
        "SELECT 1 FROM audit_events WHERE event_type=? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? LIMIT 1",
        (POLICY_EVENT, task),
    ).fetchone()
    return bool(workload_selection_recorded(store, task)
                or history is not None
                or (root is not None and (root / DEFAULT_SNAPSHOT).exists()))


def current_policy(store: Store, task: str, candidate: str, base: str, project: Path | None = None, *, record_refusal: bool = True) -> dict[str, object]:
    from .config import load_config
    from .contracts import bound_contract_from_record
    from .fast_forward import landing_evidence_problem
    from .workload_preflight import (
        frozen_workload_selection_problem,
        preflight_workload,
        task_admission_problem,
        workload_identity,
    )

    root = project_root(store, project)
    if root is None:
        raise ExactDeliveryError("delivery_project_missing")
    report = preflight_workload(root, store)
    problem = frozen_workload_selection_problem(root, store, task, report=report)
    if problem:
        raise ExactDeliveryError(problem)
    selection = workload_identity(report, task)
    if selection is None:
        raise ExactDeliveryError("delivery_workload_missing")
    problem = landing_evidence_problem(store, task, candidate, root)
    if problem:
        raise ExactDeliveryError(problem)
    config = load_config(root)
    merger = _merger(config.approval_authority)
    if config.merging.mode != "pr_only" or not config.merging.required_checks or not base:
        raise ExactDeliveryError("delivery_policy_missing")
    if not config.github.owner or not config.github.repo:
        raise ExactDeliveryError("delivery_repository_missing")
    bound = bound_contract_from_record(dict(store.contract_binding(task, candidate)))
    problem = task_admission_problem(root, store, task, bound.contract, report=report)
    if problem:
        raise ExactDeliveryError("delivery_contract_scope_changed")
    return {
        "version": 1, "task_id": task, "candidate_sha": candidate,
        "repository": f"{config.github.owner}/{config.github.repo}".casefold(),
        "base": base, "mode": config.merging.mode,
        "required_checks": sorted(config.merging.required_checks),
        "check_app_id": config.merging.check_app_id, "merger": merger,
        "workload_selection_digest": digest({"task_id": task, **selection}),
        "contract_binding": bound.evidence_payload(),
        "approval_receipt_id": _approval_receipt(store, root, task, candidate, record_refusal=record_refusal),
    }


def _approval_receipt(store: Store, root: Path, task: str, candidate: str, *, record_refusal: bool = True) -> str | None:
    from .spec_planning import BOUNDARY_PROMOTION, check_accountable_approval

    decision = check_accountable_approval(store, root, task, BOUNDARY_PROMOTION, candidate_sha=candidate, record_refusal=record_refusal)
    if decision is not None and (not decision.allowed or not decision.receipt_id):
        raise ExactDeliveryError("delivery_approval_missing")
    return None if decision is None else decision.receipt_id


def _merger(authority: ApprovalAuthority | None) -> str | None:
    if authority is None:
        return None
    prefix, sep, actor = authority.approver_id.partition(":")
    if not sep or prefix.casefold() != "github" or not actor.strip():
        raise ExactDeliveryError("delivery_merger_identity_unresolved")
    return str(actor).casefold()


def _frozen(store: Store, task: str, candidate: str, expected: dict[str, object]) -> bool:
    rows = list(_events(store, POLICY_EVENT, task, candidate))
    if len(rows) > 1 or any(set(row) != {"task_id", "candidate_sha", "policy"} or digest(row["policy"]) != digest(expected) for row in rows):
        raise ExactDeliveryError("delivery_policy_changed")
    return bool(rows)


def prepare_publication(store: Store, task: str, candidate: str, base: str, project: Path | None = None) -> dict[str, object] | None:
    if not required(store, task, project):
        return None
    policy = current_policy(store, task, candidate, base, project)
    existing = list(_events(store, "delivery.pr_published", task, candidate))
    if existing:
        verify_publication(store, task, candidate, existing[0], project)
    with receipt_transaction(store):
        if not _frozen(store, task, candidate, policy):
            record_audit(store, POLICY_EVENT, {"task_id": task, "candidate_sha": candidate, "policy": policy})
    _frozen(store, task, candidate, policy)
    return policy


def verify_policy(store: Store, task: str, candidate: str, base: str, policy: object, project: Path | None = None, *, record_refusal: bool = True) -> dict[str, object]:
    expected = current_policy(store, task, candidate, base, project, record_refusal=record_refusal)
    if digest(policy) != digest(expected) or not _frozen(store, task, candidate, expected):
        raise ExactDeliveryError("delivery_policy_missing_or_changed")
    return expected


def verify_publication(store: Store, task: str, candidate: str, published: dict[str, object], project: Path | None = None, *, record_refusal: bool = True) -> dict[str, object]:
    policy = verify_policy(store, task, candidate, str(published.get("base") or ""), published.get("delivery_policy"), project, record_refusal=record_refusal)
    if (published.get("candidate_sha") != candidate or published.get("head_sha") != candidate
            or published.get("repository") != policy["repository"]):
        raise ExactDeliveryError("delivery_publication_identity_changed")
    records = list(_events(store, "delivery.pr_published", task, candidate))
    if len(records) != 1 or digest(records[0]) != digest(published):
        raise ExactDeliveryError("delivery_publication_history_conflict")
    publication_number(published)
    return policy


def publication_number(published: dict[str, object]) -> int:
    url = urlsplit(str(published.get("pr_url", "")))
    match = re.fullmatch(r"/([^/]+)/([^/]+)/pull/([1-9][0-9]*)", url.path)
    if url.scheme != "https" or url.netloc != "github.com" or url.query or url.fragment or match is None:
        raise ExactDeliveryError("delivery_publication_url_invalid")
    if f"{match[1]}/{match[2]}".casefold() != published.get("repository"):
        raise ExactDeliveryError("delivery_publication_repository_changed")
    return int(match[3])


def record_divergence(store: Store, task: str, candidate: str, published: str, merged: str) -> None:
    payload = {"task_id": task, "candidate_sha": candidate, "published_head_sha": published, "merged_head_sha": merged}
    if payload not in list(_events(store, DIVERGED_EVENT, task, candidate)):
        record_audit(store, DIVERGED_EVENT, payload)


def verified_merge(store: Store, task: str, candidate: str | None, *, record_refusal: bool = True) -> bool:
    from .delivery_state import publication_record

    if candidate is None:
        return False
    published = publication_record(store, task, candidate)
    if published is None:
        return False
    try:
        policy = verify_publication(store, task, candidate, published, record_refusal=record_refusal)
    except (ValueError, TypeError, KeyError):
        return False
    if next(_events(store, DIVERGED_EVENT, task, candidate), None) is not None:
        return False
    try:
        rows = list(_events(store, "delivery.pr_merged_observed", task, candidate))
        return len(rows) == 1 and _merge_matches(rows[0], policy, candidate, published)
    except (ValueError, TypeError, KeyError):
        return False


def _sha(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def _merge_shape(row: dict[str, object]) -> bool:
    fields = {"task_id", "candidate_sha", "repository", "pr", "published_head_sha", "merged_head_sha", "merge_commit_sha",
              "base", "merged_by", "head_changed_after_publication", "observed_external_merge", "delivery_policy_digest", "hosted_checks", "at"}
    at = row.get("at")
    return (set(row) == fields and type(row.get("pr")) is int and _sha(row.get("merge_commit_sha"))
            and type(at) in (float, int) and math.isfinite(float(str(at))) and float(str(at)) > 0
            and row.get("head_changed_after_publication") is False and row.get("observed_external_merge") is True
            and isinstance(row.get("merged_by"), str) and bool(str(row["merged_by"]).strip()))


def _merge_matches(row: dict[str, object], policy: dict[str, object], candidate: str, published: dict[str, object]) -> bool:
    from .autonomy.github_adapter import required_check_runs_ready

    return (_merge_shape(row) and row.get("delivery_policy_digest") == digest(policy)
            and row.get("task_id") == policy["task_id"] and row.get("candidate_sha") == candidate
            and row.get("pr") == publication_number(published)
            and row.get("published_head_sha") == row.get("merged_head_sha") == candidate
            and row.get("repository") == policy["repository"] and row.get("base") == policy["base"]
            and (policy["merger"] is None or str(row.get("merged_by", "")).casefold() == policy["merger"])
            and bool(required_check_runs_ready(row.get("hosted_checks"), candidate, policy["required_checks"], policy["check_app_id"])))


def validate_merge_observation(store: Store, task: str, candidate: str, observation: dict[str, object]) -> bool:
    """Validate new evidence and any prior receipt before idempotent reuse."""
    from .delivery_state import publication_record

    published = publication_record(store, task, candidate)
    if published is None:
        raise ExactDeliveryError("delivery_publication_missing")
    policy = verify_publication(store, task, candidate, published)
    rows = list(_events(store, "delivery.pr_merged_observed", task, candidate))
    if not _merge_matches(observation, policy, candidate, published):
        raise ExactDeliveryError("delivery_merge_observation_invalid")
    if not rows:
        return False
    if len(rows) != 1 or not _merge_matches(rows[0], policy, candidate, published):
        raise ExactDeliveryError("delivery_merge_history_invalid")
    stable = set(observation) - {"at", "hosted_checks"}
    if any(rows[0].get(key) != observation[key] for key in stable):
        raise ExactDeliveryError("delivery_merge_history_conflict")
    return True
