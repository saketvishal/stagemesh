"""Code-owned review-role context across the existing fallback adapter.

The adapter records process cleanup; Reviewer records whether the returned work
is a valid stage result. Neither provider prose nor argv selects a logical role.
"""
from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path

from .domain import ExecutionStatus
from .persistence import Store
from .provider_operations import (
    DispatchIntent, JsonObject, OperationRefusal, cancel_unstarted,
    current_review_inputs, finish_attempt, reserve_attempt,
)


@dataclass
class ReviewDispatch:
    store: Store
    project: Path
    task: str
    candidate: str
    role: str
    pending: DispatchIntent | None = None
    cleanup_confirmed: bool = False


_current: ContextVar[ReviewDispatch | None] = ContextVar('review_dispatch_operation', default=None)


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


def enter_review(store: Store, project: Path, task: str, candidate: str, role: str | None) -> Token[ReviewDispatch | None]:
    if role not in {None, 'normal', 'adverse'}:
        raise OperationRefusal('operation_role_invalid')
    scope = ReviewDispatch(store, project.resolve(), task, candidate, 'REVIEW_ADVERSE' if role == 'adverse' else 'REVIEW_NORMAL')
    return _current.set(scope)


def leave_review(token: Token[ReviewDispatch | None]) -> None:
    try:
        scope = _current.get()
        if scope is not None and scope.pending is not None:
            finish_attempt(scope.store, scope.pending, ExecutionStatus.UNKNOWN, result='review_outcome_unconfirmed')
    finally:
        _current.reset(token)


def reserve_review(store: Store, project: Path, task: str, candidate: str, command: JsonObject) -> DispatchIntent | None:
    scope = _current.get()
    role = scope.role if scope is not None else 'REVIEW_NORMAL'
    inputs = current_review_inputs(store, project, task, candidate, role)
    if inputs is None:
        return None
    if scope is None or (scope.store is not store or scope.project != project.resolve() or scope.task != task or scope.candidate != candidate):
        raise OperationRefusal('operation_review_context_missing')
    if scope.pending is not None:
        raise OperationRefusal('operation_unknown')
    scope.pending = reserve_attempt(store, inputs, claim_id=None, command=command)
    scope.cleanup_confirmed = False
    return scope.pending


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
