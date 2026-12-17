"""What "done" means: the honest delivery state of a task, read from the ledger.

Ledger `DONE` only says the lifecycle finished and the candidate was integrated into some ref. Whether the work was published,
checked and merged upstream is a different fact, and so is whether the upstream issue was closed. This module derives one state
from facts the ledger already records plus two it now records (`delivery.pr_published`, `delivery.externally_blocked`):

    IN_PROGRESS            not ledger-DONE yet (implementation, validation, review or integration is still ahead)
    INTEGRATED_LOCALLY     ledger DONE in local mode: integrated into the local integration branch, nothing pushed
    STAGED                 ledger DONE in PR mode: on the wave staging ref, no PR published
    DELIVERY_PENDING       publication was deferred (window deadline, publisher unavailable or failed); the work is preserved
    PUBLISHED              PR open for the exact integrated head
    AWAITING_CHECKS        PR open and the landing guard is waiting for hosted checks or mergeability
    MERGED                 the task candidate landed upstream in a verified merge
    EXTERNALLY_BLOCKED     an external permission or approval is required; recorded once, never worked around

`complete` is true only for MERGED, or INTEGRATED_LOCALLY when the operator chose local mode. Upstream issue closure is derived
from MERGED, never from ledger DONE.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from .audit import record_audit
from .domain import Stage, TaskStatus
from .objective_delivery import objective_delivery_problem
from .persistence import Store

PR_PUBLISHED = "delivery.pr_published"
PR_MERGED_OBSERVED = "delivery.pr_merged_observed"
EXTERNALLY_BLOCKED = "delivery.externally_blocked"
DELIVERY_UNBLOCKED = "delivery.unblocked"
PENDING = "task.pr_delivery_pending"
MERGED_EVENTS = ("window.fast_forward_merged", PR_MERGED_OBSERVED)
LANDING_STATUS = "window.landing_status"
LANDING_RESULT = "window.landing_result"

STAGING_MARKER = "wave/"

_PERMISSION_PATTERN = re.compile(
    r"permission denied|permission to \S+ denied|authentication failed|not authorized|unauthorized|protected branch|"
    r"resource not accessible|must have admin|access denied|please make sure you have the correct access rights|"
    r"\b(?:http|status|error|code)[: ]+(?:401|403)\b|\b(?:401|403)\s+(?:forbidden|unauthorized)\b|\bforbidden\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Delivery:
    state: str
    complete: bool
    detail: str
    pr_url: str | None = None
    head_sha: str | None = None

    def label(self) -> str:
        return f"{self.state.replace('_', ' ').lower()}: {self.detail}" if self.detail else self.state.replace("_", " ").lower()

    def to_dict(self) -> dict[str, Any]:
        return {"state": self.state, "complete": self.complete, "detail": self.detail, "pr_url": self.pr_url, "head_sha": self.head_sha}


def _loads(raw: object) -> dict[str, Any]:
    try:
        value = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _latest(
    store: Store, event_type: str, task_id: str, candidate: str | None = None, repository: str | None = None
) -> dict[str, Any] | None:
    """The newest event of this type for exactly this task (and candidate / repository when given).

    Identity is compared on the decoded payload, never on its JSON text: `json.dumps` escapes quotes, backslashes and non-ASCII
    characters, and SQL `LIKE` treats `%` and `_` as wildcards, so a text pattern both misses and over-matches real task ids.
    """
    rows = store.conn.execute(
        "SELECT payload FROM audit_events WHERE event_type=? AND json_extract(payload, '$.task_id') = ? ORDER BY created_at DESC, rowid DESC",
        (event_type, task_id),
    ).fetchall()
    for row in rows:
        payload = _loads(row["payload"])
        if payload.get("task_id") != task_id:
            continue
        if candidate is not None and payload.get("candidate_sha") not in (None, candidate):
            continue
        recorded = payload.get("repository")
        if repository is not None and recorded is not None and str(recorded).casefold() != repository.casefold():
            continue
        return payload
    return None


def is_permission_denial(message: str) -> bool:
    if "rate limit" in message.casefold():  # a 403 that is only throttling is transient, not a missing permission
        return False
    return bool(_PERMISSION_PATTERN.search(message))


# Landing guard outcomes where simply asking again later can change the answer. Everything else it reports (hosted CI failed, PR
# closed, head or base changed, conflicts, policy or evidence problems) is a fact that waiting does not fix: it needs a decision.
_RETRYABLE_LANDING = (
    "hosted ci deadline reached", "github mergeability remained unknown", "merge_deadline_reached", "hosted checks missing after",
    "queue admission", "queue_paused", "landing recovery deadline reached", "deadline reached while verifying pending prs",
)


def landing_retryable(reason: str) -> bool:
    text = reason.casefold()
    return not is_permission_denial(reason) and any(prefix in text for prefix in _RETRYABLE_LANDING)


def record_landing_result(store: Store, task_id: str, candidate_sha: str | None, reason: str) -> dict[str, Any]:
    """Record why a landing attempt did not merge, and whether a later attempt could do better."""
    payload = {
        "task_id": task_id, "candidate_sha": candidate_sha, "reason": reason[:300],
        "permission_denied": is_permission_denial(reason), "retryable": landing_retryable(reason), "at": time.time(),
    }
    record_audit(store, LANDING_RESULT, payload)
    return payload


def latest_landing_result(store: Store, task_id: str, candidate: str | None = None, since: float = 0.0) -> dict[str, Any] | None:
    found = _latest(store, LANDING_RESULT, task_id, candidate)
    return found if found is not None and float(found.get("at", 0.0)) >= since else None


_PULL_URL = re.compile(r"^https?://[^/\s]+/([^/\s]+)/([^/\s]+)/pull/\d+(?:[/?#].*)?$", re.IGNORECASE)


def pr_url_repository(url: str | None) -> str | None:
    """`owner/repo` (lower-cased) of a GitHub pull-request URL, or None when it is not one."""
    match = _PULL_URL.match(url or "")
    return None if match is None else f"{match.group(1)}/{match.group(2)}".casefold()

PR_CREATION_INTENT = "delivery.pr_creation_intent"
PR_CREATION_NOT_STARTED = "delivery.pr_creation_not_started"
_CREATION_FIELDS = {"task_id", "repository", "base", "head_ref", "candidate_sha", "policy_digest"}
_NOT_STARTED_REASONS = {"deadline_before_spawn", "executable_not_found"}


def _creation_fields(value: dict[str, Any]) -> set[str]:
    return _CREATION_FIELDS | ({"draft"} if value.get("draft") is True else set())


def _release_unstarted_intent(active: dict[str, dict[str, Any]], receipt: Any) -> str:
    if (not isinstance(receipt, dict) or set(receipt) != {"version", "task_id", "intent_id", "intent_digest", "reason"}
            or type(receipt["version"]) is not int or receipt["version"] != 1
            or receipt["reason"] not in _NOT_STARTED_REASONS):
        raise ValueError("invalid no-start receipt")
    intent = active.get(receipt["intent_id"])
    if (intent is None or receipt["task_id"] != intent["task_id"]
            or receipt["intent_digest"] != intent["intent_digest"]):
        raise ValueError("no-start receipt does not bind an active intent")
    del active[receipt["intent_id"]]
    return intent["intent_digest"]


def _creation_intents(store: Store, task_id: str) -> dict[str, dict[str, Any]]:
    from .exact_delivery import _unique_object, digest
    active: dict[str, dict[str, Any]] = {}
    active_digests: set[str] = set()
    events = store.conn.execute("SELECT id,event_type,payload FROM audit_events WHERE event_type IN (?,?) ORDER BY rowid",
                                (PR_CREATION_INTENT, PR_CREATION_NOT_STARTED))
    for row in events:
        try:
            value = json.loads(row["payload"], object_pairs_hook=_unique_object)
            if row["event_type"] == PR_CREATION_NOT_STARTED:
                active_digests.remove(_release_unstarted_intent(active, value))
                continue
            if (not isinstance(value, dict) or set(value) != _creation_fields(value) | {"version", "intent_digest"}
                    or type(value["version"]) is not int or value["version"] != (2 if value.get("draft") else 1)
                    or any(not isinstance(value[key], str) or not value[key] for key in
                           ("task_id", "repository", "base", "head_ref", "candidate_sha"))
                    or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value["candidate_sha"])
                    or (value["policy_digest"] is not None and
                        (not isinstance(value["policy_digest"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["policy_digest"])))
                    or value["intent_digest"] != digest({key: item for key, item in value.items() if key != "intent_digest"})
                    or value["intent_digest"] in active_digests):
                raise ValueError("creation identity")
            original = f"wave/task-{value['task_id']}"
            if value["head_ref"] not in {original, f"{original}-{value['candidate_sha'][:7]}"}:
                raise ValueError("creation branch")
            active_digests.add(value["intent_digest"])
            active[row["id"]] = value
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeError("pr_creation_history_invalid") from exc
    return {intent_id: value for intent_id, value in active.items() if value["task_id"] == task_id}


def _creation_published(store: Store, intent: dict[str, Any]) -> bool:
    from .exact_delivery import digest, publication_number
    published = publication_record(store, intent["task_id"], intent["candidate_sha"], intent["repository"])
    if published is None:
        return False
    try:
        publication_number(published)
    except ValueError:
        return False
    policy = published.get("delivery_policy")
    return (
        published.get("candidate_sha") == intent["candidate_sha"]
        and published.get("repository") == intent["repository"]
        and published.get("head_sha") == intent["candidate_sha"]
        and published.get("base") == intent["base"]
        and (digest(policy) if policy is not None else None) == intent["policy_digest"]
    )


def reserved_pr_branch(store: Store, identity: dict[str, Any]) -> str | None:
    """Recover the exact reserved branch, or hold if another authority owns an unresolved write."""
    branch = None
    for value in _creation_intents(store, str(identity["task_id"])).values():
        if value.get("draft") == identity.get("draft") and all(value.get(key) == item for key, item in identity.items()):
            if branch is not None:
                raise RuntimeError("pr_creation_history_invalid: multiple intents match the same authority")
            branch = value["head_ref"]
        elif not _creation_published(store, value):
            raise RuntimeError("pr_creation_authority_changed: reconcile the retained creation intent first")
    return branch


def pr_creation_consumed(store: Store, identity: dict[str, Any]) -> bool:
    return reserved_pr_branch(store, identity) is not None


def reserve_pr_creation(store: Store, identity: dict[str, Any]) -> str:
    """Consume one external-write reservation in the existing ledger before starting any process."""
    from .exact_delivery import digest
    if set(identity) != _creation_fields(identity) or store.get_task(str(identity.get("task_id"))) is None:
        raise RuntimeError("pr_creation_identity_invalid")
    with store.conn.atomic():
        if pr_creation_consumed(store, identity):
            raise RuntimeError("pr_creation_outcome_unknown: exact hosted metadata must reconcile the retained intent")
        value = {"version": 2 if identity.get("draft") else 1, **identity}
        value["intent_digest"] = digest(value)
        intent_id = record_audit(store, PR_CREATION_INTENT, value)
        _creation_intents(store, str(identity["task_id"]))
    return intent_id


def record_pr_creation_not_started(store: Store, task_id: str, intent_id: str, reason: str) -> None:
    """Preserve a code-owned proof that a particular reserved process never launched."""
    with store.conn.atomic():
        intent = _creation_intents(store, task_id).get(intent_id)
        if reason not in _NOT_STARTED_REASONS or intent is None or _creation_published(store, intent):
            raise RuntimeError("pr_creation_no_start_invalid")
        record_audit(store, PR_CREATION_NOT_STARTED, {"version": 1, "task_id": task_id, "intent_id": intent_id,
                                                    "intent_digest": intent["intent_digest"], "reason": reason})
        _creation_intents(store, task_id)

def record_publication(
    store: Store, task_id: str, pr_url: str, head_sha: str, base: str, *, repository: str | None = None,
    task_candidate_sha: str | None = None, delivery_policy: dict | None = None,
) -> None:
    """Record the PR's identity and the exact head it was opened for (and the repository, when known)."""
    repository = repository or pr_url_repository(pr_url)
    from . import exact_delivery

    candidate = task_candidate_sha or head_sha
    problem = objective_delivery_problem(store, task_id, candidate)
    if problem:
        raise ValueError(problem)
    if head_sha != candidate and objective_delivery_problem(store, task_id, head_sha):
        raise ValueError("objective_evidence_invalid")
    if exact_delivery.required(store, task_id):
        policy = exact_delivery.verify_policy(store, task_id, candidate, base, delivery_policy)
        if head_sha != candidate or repository != policy["repository"]:
            raise exact_delivery.ExactDeliveryError("delivery_publication_identity_changed")
    payload = {
        "task_id": task_id, "pr_url": pr_url, "candidate_sha": task_candidate_sha or head_sha,
        "head_sha": head_sha, "base": base, "repository": repository,
        **({"delivery_policy": delivery_policy} if delivery_policy is not None else {}),
    }
    with exact_delivery.receipt_transaction(store):
        problem = objective_delivery_problem(store, task_id, candidate)
        if problem:
            raise ValueError(problem)
        if head_sha != candidate and objective_delivery_problem(store, task_id, head_sha):
            raise ValueError("objective_evidence_invalid")
        if exact_delivery.required(store, task_id):
            exact_delivery.verify_policy(store, task_id, candidate, base, delivery_policy)
            existing = publication_record(store, task_id, candidate)
            if existing is not None:
                exact_delivery.verify_publication(store, task_id, candidate, existing)
                if existing != payload:
                    raise exact_delivery.ExactDeliveryError("delivery_publication_history_conflict")
                return
        record_audit(store, PR_PUBLISHED, payload)


def publication_record(
    store: Store, task_id: str, candidate_sha: str, repository: str | None = None
) -> dict[str, Any] | None:
    return _latest(store, PR_PUBLISHED, task_id, candidate_sha, repository)


def record_observed_merge(
    store: Store,
    task_id: str,
    candidate_sha: str,
    *,
    repository: str,
    pr: int,
    published_head_sha: str,
    merged_head_sha: str,
    merge_commit_sha: str,
    base: str,
    merged_by: str,
    delivery_policy_digest: str | None = None,
    hosted_checks: dict | None = None,
) -> bool:
    """Record one externally completed, identity- and ancestry-verified delivery."""
    from . import exact_delivery

    if objective_delivery_problem(store, task_id, candidate_sha):
        return False
    strict = exact_delivery.required(store, task_id)
    payload = {
        "task_id": task_id,
        "candidate_sha": candidate_sha,
        "repository": repository.casefold(),
        "pr": pr,
        "published_head_sha": published_head_sha,
        "merged_head_sha": merged_head_sha,
        "merge_commit_sha": merge_commit_sha,
        "base": base,
        "merged_by": merged_by,
        "head_changed_after_publication": merged_head_sha != published_head_sha,
        "observed_external_merge": True,
        **({"delivery_policy_digest": delivery_policy_digest} if delivery_policy_digest is not None else {}),
        **({"hosted_checks": hosted_checks} if hosted_checks is not None else {}),
        "at": time.time(),
    }
    with exact_delivery.receipt_transaction(store):
        if objective_delivery_problem(store, task_id, candidate_sha):
            return False
        if any(head != candidate_sha and objective_delivery_problem(store, task_id, head)
               for head in (published_head_sha, merged_head_sha)):
            return False
        if strict:
            if exact_delivery.validate_merge_observation(store, task_id, candidate_sha, payload):
                return False
        elif _latest(store, PR_MERGED_OBSERVED, task_id, candidate_sha, repository) is not None:
            return False
        record_audit(store, PR_MERGED_OBSERVED, payload)
    return True


def record_external_block(store: Store, task_id: str, candidate_sha: str | None, reason: str, needed: str) -> bool:
    """Record an external-permission blocker once per task and candidate. Returns False when it was already on record."""
    existing = _latest(store, EXTERNALLY_BLOCKED, task_id, candidate_sha)
    cleared = _latest(store, DELIVERY_UNBLOCKED, task_id)
    if existing is not None and (cleared is None or cleared.get("at", 0) < existing.get("at", 0)):
        return False
    record_audit(store, EXTERNALLY_BLOCKED, {"task_id": task_id, "candidate_sha": candidate_sha, "reason": reason[:400], "needed": needed, "at": time.time()})
    return True


def clear_external_block(store: Store, task_id: str, actor: str, reason: str) -> None:
    record_audit(store, DELIVERY_UNBLOCKED, {"task_id": task_id, "actor": actor, "reason": reason[:300], "at": time.time()})


def externally_blocked(store: Store, task_id: str) -> dict[str, Any] | None:
    """The open external-permission blocker for this task, if any (a later explicit unblock clears it)."""
    blocked = _latest(store, EXTERNALLY_BLOCKED, task_id)
    if blocked is None:
        return None
    cleared = _latest(store, DELIVERY_UNBLOCKED, task_id)
    return None if cleared is not None and cleared.get("at", 0) >= blocked.get("at", 0) else blocked


def task_delivery(store: Store, task_id: str, repository: str | None = None) -> Delivery:
    """Honest delivery state. With `repository` ("owner/repo"), a PR recorded for another repository is not this task's PR."""
    task = store.get_task(task_id)
    latest = store.latest_candidate(task_id)
    sha = None if latest is None else str(latest["sha"])
    problem = objective_delivery_problem(store, task_id, sha, record=False) or _objective_history_problem(store, task_id, sha)
    if problem:
        return Delivery("OBJECTIVE_BLOCKED", False, problem + ": design/requirements owner review required", None, sha)
    done = task is not None and (task["stage"] == Stage.DONE or task["status"] == TaskStatus.DONE)
    published = _latest(store, PR_PUBLISHED, task_id, sha, repository)
    if published is not None and repository is not None:
        url_repository = pr_url_repository(str(published.get("pr_url")))
        if url_repository is not None and url_repository != repository.casefold():
            published = None
    pr_url = None if published is None else str(published.get("pr_url"))
    published_head = sha if published is None else str(published.get("head_sha") or published.get("candidate_sha"))
    blocked = externally_blocked(store, task_id)
    if blocked is not None and not _merged(store, task_id, sha):
        return Delivery("EXTERNALLY_BLOCKED", False, f"needs {blocked.get('needed')}: {blocked.get('reason')}", pr_url, sha)
    if _merged(store, task_id, sha):
        return Delivery("MERGED", True, "the task candidate landed upstream in a verified merge", pr_url, sha)
    if published is not None:
        status = _latest(store, LANDING_STATUS, task_id, sha, repository)
        if status is not None and status.get("state") in {"waiting", "refresh required", "blocked"}:
            return Delivery("AWAITING_CHECKS", False, f"{status.get('state')}: {str(status.get('reason'))[:160]}", pr_url, published_head)
        detail = ("PR open for the reviewed batch head containing this candidate; not merged"
                  if published.get("head_sha", sha) != sha else "PR open for the exact integrated head; not merged")
        return Delivery("PUBLISHED", False, detail, pr_url, published_head)
    if not done:
        pending = _latest(store, PENDING, task_id, sha)
        if pending is not None:
            return Delivery("DELIVERY_PENDING", False, f"verified work preserved; {pending.get('reason', 'publication deferred')}", None, sha)
        return Delivery("IN_PROGRESS", False, "the lifecycle has not finished", None, sha)
    from .exact_delivery import required

    if required(store, task_id):
        return Delivery("DELIVERY_PENDING", False, "governed delivery requires verified exact-head publication and merge", None, sha)
    ref = _integration_ref(store, task_id, sha)
    if ref is not None and STAGING_MARKER in ref:
        return Delivery("STAGED", False, f"integrated on {ref}; no PR published and nothing merged", None, sha)
    return Delivery("INTEGRATED_LOCALLY", True, f"integrated into {ref or 'the local integration branch'}; nothing pushed upstream", None, sha)


def _objective_history_problem(store: Store, task_id: str, sha: str | None) -> str | None:
    for event in (PR_PUBLISHED, *MERGED_EVENTS):
        receipt = _latest(store, event, task_id, sha)
        if receipt is None:
            continue
        for key in ("head_sha", "published_head_sha", "merged_head_sha"):
            if key in receipt and receipt[key] != sha:
                problem = objective_delivery_problem(store, task_id, receipt[key], record=False)
                if problem:
                    return problem
    return None


def _merged(store: Store, task_id: str, sha: str | None) -> bool:
    from . import exact_delivery

    if exact_delivery.required(store, task_id):
        return exact_delivery.verified_merge(store, task_id, sha)
    return any(_latest(store, event, task_id, sha) is not None for event in MERGED_EVENTS)


def _integration_ref(store: Store, task_id: str, sha: str | None) -> str | None:
    if sha is None:
        return None
    row = store.conn.execute(
        "SELECT payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind='INTEGRATION' AND status='PASSED' ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task_id, sha),
    ).fetchone()
    return None if row is None else (_loads(row["payload"]).get("integration_ref") or None)
