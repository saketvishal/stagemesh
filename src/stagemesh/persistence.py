from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .domain import (
    EvidenceKind,
    EvidenceStatus,
    ExecutionKind,
    ExecutionStatus,
    ProcessIdentity,
    Stage,
    TaskStatus,
)
from .execution_ownership import RESEARCH_PROCESS_TREE, execution_tree_unresolved
from .migrations import apply_migrations, current_schema_version, latest_schema_version

SCHEMA_VERSION = latest_schema_version()


MAX_CANONICAL_CONTRACT_CHARS = 10000
MAX_CAPABILITY_POLICY_CHARS = 10000
PLANNING_APPROVAL_EVENT = "planning_approval_recorded"  # equals spec_planning.APPROVAL_RECEIPT_EVENT (tested)
RETRY_EVENT_KINDS = {
    "task.auto_retried_provider_failure": "automatic_provider",
    "task.block_reentered": "blocked_reentry",
    "task.remediation_queued": "remediation",
    "task.operator_retry_requested": "operator",
}


class StoreValidationError(ValueError):
    pass


class _StoreConnection(sqlite3.Connection):
    """An explicit outer transaction owns commits made by nested Store helpers."""

    _atomic = False
    _rollback_only = False

    @contextmanager
    def atomic(self) -> Iterator[None]:
        if self.in_transaction or self._atomic:
            raise StoreValidationError('atomic publication requires a committed connection')
        self.execute('BEGIN IMMEDIATE')
        self._atomic, self._rollback_only = True, False
        try:
            yield
            if self._rollback_only:
                raise StoreValidationError('atomic publication contains a rolled-back operation')
            super().commit()
        except BaseException:
            super().rollback()
            raise
        finally:
            self._atomic, self._rollback_only = False, False

    def commit(self) -> None:
        if not self._atomic:
            super().commit()

    def rollback(self) -> None:
        if self._atomic:
            self._rollback_only = True
        else:
            super().rollback()

    def __exit__(self, exc_type, exc_value, traceback):
        if self._atomic:
            self._rollback_only |= exc_type is not None
            return False
        return super().__exit__(exc_type, exc_value, traceback)

    def executescript(self, sql_script, /):
        if self._atomic:
            raise StoreValidationError('scripts cannot implicitly commit an atomic publication')
        return super().executescript(sql_script)


class Store:
    def __init__(self, db_path: Path, *, read_only: bool = False):
        self.db_path = Path(db_path)
        if read_only:
            self.conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True,
                                        factory=_StoreConnection)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.db_path, factory=_StoreConnection)
            self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 5000")

    def close(self) -> None:
        self.conn.close()

    def migrate(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                stage TEXT NOT NULL,
                status TEXT NOT NULL,
                source TEXT NOT NULL,
                source_id TEXT,
                project TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(source, source_id)
            );
            CREATE TABLE IF NOT EXISTS task_dependencies (
                task_id TEXT NOT NULL REFERENCES tasks(id),
                depends_on_task_id TEXT NOT NULL REFERENCES tasks(id),
                PRIMARY KEY(task_id, depends_on_task_id)
            );
            CREATE TABLE IF NOT EXISTS claims (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                worker_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                lease_expires_at REAL NOT NULL,
                active INTEGER NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_claim
                ON claims(task_id) WHERE active = 1;
            CREATE TABLE IF NOT EXISTS executions (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                claim_id TEXT REFERENCES claims(id),
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                pid INTEGER,
                process_create_time REAL,
                boot_id TEXT,
                executable TEXT,
                candidate_sha TEXT,
                started_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS candidates (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                sha TEXT NOT NULL,
                produced_by TEXT NOT NULL,
                durable_handoff INTEGER NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE(task_id, sha)
            );
            CREATE TABLE IF NOT EXISTS contract_bindings (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                candidate_sha TEXT NOT NULL,
                baseline_sha TEXT,
                version INTEGER NOT NULL,
                digest TEXT NOT NULL,
                canonical_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE(task_id, candidate_sha)
            );
            CREATE TABLE IF NOT EXISTS evidence (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                candidate_sha TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS source_cache (
                source TEXT NOT NULL,
                source_id TEXT NOT NULL,
                state TEXT NOT NULL,
                status TEXT NOT NULL,
                retry_after REAL,
                updated_at REAL NOT NULL,
                PRIMARY KEY(source, source_id)
            );
            CREATE TABLE IF NOT EXISTS objectives (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workers (
                id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                capabilities TEXT NOT NULL,
                pid INTEGER,
                process_create_time REAL,
                boot_id TEXT,
                executable TEXT,
                heartbeat_at REAL NOT NULL,
                lease_expires_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS source_events (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                source_id TEXT NOT NULL,
                direction TEXT NOT NULL,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS findings (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                candidate_sha TEXT NOT NULL,
                severity TEXT NOT NULL,
                message TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS remediation_attempts (
                id TEXT PRIMARY KEY,
                finding_id TEXT NOT NULL REFERENCES findings(id),
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS work_packets (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                stage TEXT NOT NULL,
                worker_id TEXT,
                candidate_sha TEXT,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit_events (
                id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS retry_attempts (
                retry_event_id TEXT PRIMARY KEY REFERENCES audit_events(id),
                task_id TEXT NOT NULL REFERENCES tasks(id),
                kind TEXT NOT NULL,
                state TEXT NOT NULL,
                claim_id TEXT REFERENCES claims(id),
                execution_id TEXT REFERENCES executions(id),
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_retry_per_claim
                ON retry_attempts(claim_id) WHERE claim_id IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS one_retry_per_execution
                ON retry_attempts(execution_id) WHERE execution_id IS NOT NULL;
            CREATE TABLE IF NOT EXISTS retry_state (
                key TEXT PRIMARY KEY,
                attempts INTEGER NOT NULL,
                next_attempt_at REAL NOT NULL,
                reason TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_baselines (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                baseline_sha TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_contracts (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                baseline_sha TEXT NOT NULL,
                version INTEGER NOT NULL,
                digest TEXT NOT NULL,
                canonical_json TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_capability_policies (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                digest TEXT NOT NULL,
                canonical_json TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_remediations (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                stage TEXT NOT NULL,
                candidate_sha TEXT NOT NULL,
                cleared INTEGER NOT NULL DEFAULT 0,
                budget_epoch INTEGER NOT NULL DEFAULT 0,
                retry_event_id TEXT,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS external_evidence (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                url TEXT NOT NULL,
                candidate_sha TEXT,
                notes TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            """
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (1, time.time()),
        )
        apply_migrations(self.conn)
        self.conn.commit()

    def schema_version(self) -> int:
        return current_schema_version(self.conn)

    def upsert_task(self, title: str, source: str = "local", source_id: str | None = None, project: str | None = None) -> str:
        title = _validate_text(title, "task title")
        source = _validate_text(source, "task source")
        source_id = _validate_optional_text(source_id, "task source id")
        project = _validate_optional_text(project, "task project")
        task_id = source_id or str(uuid.uuid4())
        now = time.time()
        with self.conn:
            inserted = self.conn.execute(
                """
                INSERT OR IGNORE INTO tasks(
                    id, title, stage, status, source, source_id, project, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, title, Stage.PLAN, TaskStatus.OPEN, source, source_id, project, now, now),
            ).rowcount
            if inserted:
                self.conn.execute(
                    "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
                    (
                        str(uuid.uuid4()),
                        "task.created",
                        json.dumps(
                            {"task_id": task_id, "stage": str(Stage.PLAN), "status": str(TaskStatus.OPEN)},
                            sort_keys=True,
                        ),
                        now,
                    ),
                )
            elif source_id is not None:
                self.conn.execute(
                    "UPDATE tasks SET title=?, updated_at=? WHERE source=? AND source_id=?",
                    (title, now, source, source_id),
                )
                existing = self.conn.execute(
                    "SELECT id FROM tasks WHERE source=? AND source_id=?", (source, source_id)
                ).fetchone()
                if existing is None:  # pragma: no cover - protected by the same writer transaction
                    raise sqlite3.IntegrityError("task source identity disappeared during upsert")
                task_id = str(existing["id"])
            else:  # pragma: no cover - UUID collision is not a recoverable source upsert
                raise sqlite3.IntegrityError("generated task id already exists")
        return task_id

    def add_dependency(self, task_id: str, depends_on_task_id: str) -> None:
        task_id = _validate_text(task_id, "task id")
        depends_on_task_id = _validate_text(depends_on_task_id, "dependency task id")
        self.conn.execute(
            "INSERT OR IGNORE INTO task_dependencies VALUES (?, ?)",
            (task_id, depends_on_task_id),
        )
        self.conn.commit()

    def incomplete_dependencies(self, task_id: str) -> list[str]:
        return [
            str(row["depends_on_task_id"])
            for row in self.conn.execute(
                """
                SELECT d.depends_on_task_id
                FROM task_dependencies d
                JOIN tasks t ON t.id = d.depends_on_task_id
                WHERE d.task_id=? AND t.stage != ?
                ORDER BY d.depends_on_task_id
                """,
                (task_id, Stage.DONE),
            )
        ]

    def tasks(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM tasks ORDER BY created_at"))

    def get_task(self, task_id: str) -> sqlite3.Row | None:
        task_id = _validate_text(task_id, "task id")
        return self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()

    def acquire_claim(self, task_id: str, worker_id: str, lease_seconds: float = 300, *, admission_check=None) -> str | None:
        task_id = _validate_text(task_id, "task id")
        worker_id = _validate_text(worker_id, "worker id")
        task = self.get_task(task_id)
        if not task or task["status"] == TaskStatus.DONE or task["stage"] == Stage.DONE:
            return None
        from .scheduling import Scheduler

        if not Scheduler(self).decision(task_id).eligible:
            return None  # Avoid waiting for a source writer when the previous complete snapshot already refuses admission.
        now = time.time()
        with self.conn:
            # Acquire SQLite's writer lock before the source fence check, without changing claim ownership. A stale
            # Scheduler decision cannot race a committed pending marker into expired-claim cleanup or admission.
            self.conn.execute("UPDATE tasks SET updated_at=updated_at WHERE id=?", (task_id,))
            task = self.get_task(task_id)
            if not task or task["status"] == TaskStatus.DONE or task["stage"] == Stage.DONE:
                return None
            # Import at execution time: Scheduler depends on Store. Reuse its complete policy under this writer
            # lock so a pre-sync decision cannot claim newly blocked/objective/dependency-constrained work afterward.
            if not Scheduler(self).decision(task_id).eligible:
                return None
            if admission_check is not None and not admission_check():
                return None
            from .provider_operations import recovery_problem
            if recovery_problem(self, task_id=task_id) is not None:
                return None  # lease expiry cannot prove a dispatch's outcome
            if any(execution_tree_unresolved(row) for row in self.conn.execute(
                "SELECT * FROM executions WHERE task_id=? AND status='RUNNING'", (task_id,),
            )):
                return None  # do not expire a claim or admit over unconfirmed children
            self.conn.execute(
                "UPDATE claims SET active=0 WHERE task_id=? AND active=1 AND lease_expires_at < ?",
                (task_id, now),
            )
            self.conn.execute(
                "UPDATE retry_attempts SET state='QUEUED', claim_id=NULL, updated_at=? "
                "WHERE task_id=? AND state='CLAIMED' AND claim_id IN "
                "(SELECT id FROM claims WHERE task_id=? AND active=0)",
                (now, task_id, task_id),
            )
            active = self.conn.execute(
                "SELECT id FROM claims WHERE task_id=? AND active=1", (task_id,)
            ).fetchone()
            if active:
                return None
            claim_id = str(uuid.uuid4())
            self.conn.execute(
                "INSERT INTO claims VALUES (?, ?, ?, ?, ?, 1, ?)",
                (claim_id, task_id, worker_id, task["stage"], now + lease_seconds, now),
            )
            self.conn.execute(
                "UPDATE retry_attempts SET state='CLAIMED', claim_id=?, updated_at=? "
                "WHERE retry_event_id=(SELECT retry_event_id FROM retry_attempts "
                "WHERE task_id=? AND state='QUEUED' ORDER BY created_at DESC, retry_event_id DESC LIMIT 1)",
                (claim_id, now, task_id),
            )
            self.conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=?", (TaskStatus.CLAIMED, now, task_id)
            )
            self._record_task_status_transition(
                task_id,
                str(task["status"]),
                str(TaskStatus.CLAIMED),
                str(task["stage"]),
                "claim.acquired",
                now,
            )
            return claim_id

    def start_execution(
        self,
        *,
        task_id: str,
        claim_id: str | None,
        kind: ExecutionKind,
        pid: int | None = None,
        process_create_time: float | None = None,
        boot_id: str | None = None,
        executable: str | None = None,
        candidate_sha: str | None = None,
        actor: str | None = None,
        process_tree_scope: str | None = None,
        execution_id: str | None = None,
    ) -> str:
        task_id = _validate_text(task_id, "task id")
        claim_id = _validate_optional_text(claim_id, "claim id")
        kind = _validate_enum(kind, ExecutionKind, "execution kind")
        actor = _validate_optional_text(actor, "execution actor")
        candidate_sha = _validate_optional_text(candidate_sha, "candidate sha")
        if process_tree_scope is not None and (
            process_tree_scope != RESEARCH_PROCESS_TREE or kind != ExecutionKind.REVIEW
        ):
            raise StoreValidationError("unsupported execution process tree scope")
        execution_id = _validate_optional_text(execution_id, "execution id") or str(uuid.uuid4())
        now = time.time()
        with self.conn:
            self.conn.execute(
                "INSERT INTO executions(id, task_id, claim_id, kind, status, pid, process_create_time, boot_id, "
                "executable, candidate_sha, started_at, updated_at, actor, process_tree_scope) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    execution_id,
                    task_id,
                    claim_id,
                    kind,
                    ExecutionStatus.RUNNING,
                    pid,
                    process_create_time,
                    boot_id,
                    executable,
                    candidate_sha,
                    now,
                    now,
                    actor,
                    process_tree_scope,
                ),
            )
            if claim_id is not None:
                self.conn.execute(
                    "UPDATE retry_attempts SET state='RUNNING', execution_id=?, updated_at=? "
                    "WHERE task_id=? AND claim_id=? AND state='CLAIMED'",
                    (execution_id, now, task_id, claim_id),
                )
        return execution_id

    def finish_execution(
        self,
        execution_id: str,
        status: ExecutionStatus,
        candidate_sha: str | None = None,
        *,
        actor: str | None = None,
        result: str | None = None,
        _operation_receipt_digest: str | None = None,
    ) -> None:
        """Close an execution; `updated_at` is its finish time (see timing.py). `result` is a short failure reason."""
        execution_id = _validate_text(execution_id, "execution id")
        status = _validate_enum(status, ExecutionStatus, "execution status")
        candidate_sha = _validate_optional_text(candidate_sha, "candidate sha")
        actor = _validate_optional_text(actor, "execution actor")
        result = _validate_optional_text(result, "execution result")
        now = time.time()
        with self.conn:
            from .provider_operations import may_terminalize_execution
            self.conn.execute("UPDATE executions SET updated_at=updated_at WHERE id=?", (execution_id,))
            if not may_terminalize_execution(self, execution_id, _operation_receipt_digest):
                return
            self.conn.execute(
                "UPDATE executions SET status=?, candidate_sha=COALESCE(?, candidate_sha), actor=COALESCE(?, actor), "
                "result=COALESCE(?, result), updated_at=? WHERE id=?",
                (status, candidate_sha, actor, result, now, execution_id),
            )
            self._record_retry_execution_outcome(execution_id, str(status), now)

    def retain_execution_for_cleanup(self, execution_id: str, reason: str) -> None:
        """An exited parent does not prove its inherited pipes/descendants were reaped."""
        execution_id = _validate_text(execution_id, "execution id")
        reason = _validate_text(reason, "cleanup reason")
        row = self.conn.execute("SELECT * FROM executions WHERE id=? AND status='RUNNING'", (execution_id,)).fetchone()
        if row is None:
            return
        with self.conn:
            self.conn.execute("UPDATE executions SET updated_at=updated_at WHERE id=?", (execution_id,))
            row = self.conn.execute("SELECT * FROM executions WHERE id=? AND status='RUNNING'", (execution_id,)).fetchone()
            if row is None or row["result"] == "cleanup_incomplete":
                return
            self.conn.execute(
                "UPDATE executions SET process_create_time=NULL, result='cleanup_incomplete', updated_at=? WHERE id=?",
                (time.time(), execution_id),
            )
            self.add_audit_event("execution.cleanup_incomplete", {
                "execution_id": execution_id, "task_id": row["task_id"], "reason": reason,
                "previous_process_identity": {key: row[key] for key in ("pid", "process_create_time", "boot_id", "executable")},
            })

    def add_candidate(self, task_id: str, sha: str, produced_by: str, durable_handoff: bool) -> str:
        task_id = _validate_text(task_id, "task id")
        sha = _validate_text(sha, "candidate sha")
        produced_by = _validate_text(produced_by, "candidate producer")
        if not isinstance(durable_handoff, bool):
            raise StoreValidationError("durable_handoff must be a boolean")
        cid = str(uuid.uuid4())
        self.conn.execute(
            """
            INSERT OR IGNORE INTO candidates(id, task_id, sha, produced_by, durable_handoff, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (cid, task_id, sha, produced_by, int(durable_handoff), time.time()),
        )
        self.conn.commit()
        row = self.conn.execute("SELECT id FROM candidates WHERE task_id=? AND sha=?", (task_id, sha)).fetchone()
        return str(row["id"])

    def latest_candidate(self, task_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM candidates WHERE task_id=? ORDER BY created_at DESC LIMIT 1", (task_id,)
        ).fetchone()

    def bind_contract(
        self,
        task_id: str,
        candidate_sha: str,
        baseline_sha: str | None,
        version: int,
        digest: str,
        canonical_json: str,
    ) -> str:
        task_id = _validate_text(task_id, "task id")
        candidate_sha = _validate_text(candidate_sha, "candidate sha")
        baseline_sha = _validate_optional_text(baseline_sha, "baseline sha")
        if not isinstance(version, int) or version < 1:
            raise StoreValidationError("contract version must be a positive integer")
        digest = _validate_text(digest, "contract hash", 128)
        canonical_json = _validate_text(canonical_json, "canonical contract", MAX_CANONICAL_CONTRACT_CHARS)
        binding_id = str(uuid.uuid4())
        self.conn.execute(
            """
            INSERT OR IGNORE INTO contract_bindings
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (binding_id, task_id, candidate_sha, baseline_sha, version, digest, canonical_json, time.time()),
        )
        self.conn.commit()
        row = self.contract_binding(task_id, candidate_sha)
        if row is None:
            raise StoreValidationError("contract binding was not persisted")
        return str(row["id"])

    def set_task_baseline(self, task_id: str, baseline_sha: str) -> str:
        """Record the task's immutable baseline once; later calls return the original value."""
        task_id = _validate_text(task_id, "task id")
        baseline_sha = _validate_text(baseline_sha, "baseline sha")
        self.conn.execute(
            "INSERT OR IGNORE INTO task_baselines(task_id, baseline_sha, created_at) VALUES (?, ?, ?)",
            (task_id, baseline_sha, time.time()),
        )
        self.conn.commit()
        return str(self.task_baseline(task_id))

    def task_baseline(self, task_id: str) -> str | None:
        task_id = _validate_text(task_id, "task id")
        row = self.conn.execute("SELECT baseline_sha FROM task_baselines WHERE task_id=?", (task_id,)).fetchone()
        return str(row["baseline_sha"]) if row is not None else None

    def bind_task_contract(
        self,
        task_id: str,
        baseline_sha: str,
        version: int,
        digest: str,
        canonical_json: str,
        *,
        capability_digest: str | None = None,
        capability_json: str | None = None,
    ) -> None:
        """Freeze the contract and selected capability policy; the first binding wins."""
        task_id = _validate_text(task_id, "task id")
        baseline_sha = _validate_text(baseline_sha, "baseline sha")
        digest = _validate_text(digest, "contract hash", 128)
        canonical_json = _validate_text(canonical_json, "canonical contract", MAX_CANONICAL_CONTRACT_CHARS)
        if (capability_digest is None) != (capability_json is None):
            raise StoreValidationError("capability policy digest and payload must be supplied together")
        if capability_digest is not None:
            capability_digest = _validate_text(capability_digest, "capability policy hash", 128)
            capability_json = _validate_text(
                capability_json, "canonical capability policy", MAX_CAPABILITY_POLICY_CHARS
            )
        if not isinstance(version, int) or version < 1:
            raise StoreValidationError("contract version must be a positive integer")
        now = time.time()
        with self.conn:
            inserted = self.conn.execute(
                "INSERT OR IGNORE INTO task_contracts VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, baseline_sha, version, digest, canonical_json, now),
            ).rowcount
            if inserted and capability_digest is not None:
                self.conn.execute(
                    "INSERT INTO task_capability_policies VALUES (?, ?, ?, ?)",
                    (task_id, capability_digest, capability_json, now),
                )

    def task_contract(self, task_id: str) -> sqlite3.Row | None:
        task_id = _validate_text(task_id, "task id")
        return self.conn.execute("SELECT * FROM task_contracts WHERE task_id=?", (task_id,)).fetchone()

    def task_capability_policy(self, task_id: str) -> sqlite3.Row | None:
        task_id = _validate_text(task_id, "task id")
        return self.conn.execute(
            "SELECT * FROM task_capability_policies WHERE task_id=?", (task_id,)
        ).fetchone()

    def contract_binding(self, task_id: str, candidate_sha: str) -> sqlite3.Row | None:
        task_id = _validate_text(task_id, "task id")
        candidate_sha = _validate_text(candidate_sha, "candidate sha")
        return self.conn.execute(
            "SELECT * FROM contract_bindings WHERE task_id=? AND candidate_sha=?",
            (task_id, candidate_sha),
        ).fetchone()

    def add_evidence(
        self,
        task_id: str,
        candidate_sha: str,
        kind: EvidenceKind,
        status: EvidenceStatus,
        payload: dict[str, Any] | None = None,
    ) -> str:
        task_id = _validate_text(task_id, "task id")
        candidate_sha = _validate_text(candidate_sha, "candidate sha")
        kind = _validate_enum(kind, EvidenceKind, "evidence kind")
        status = _validate_enum(status, EvidenceStatus, "evidence status")
        payload = _validate_payload(payload)
        eid = str(uuid.uuid4())
        self.conn.execute(
            "INSERT INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?)",
            (eid, task_id, candidate_sha, kind, status, json.dumps(payload or {}, sort_keys=True), time.time()),
        )
        self.conn.commit()
        return eid

    def has_evidence(self, task_id: str, sha: str, kind: EvidenceKind, status: EvidenceStatus = EvidenceStatus.PASSED) -> bool:
        task_id = _validate_text(task_id, "task id")
        sha = _validate_text(sha, "candidate sha")
        kind = _validate_enum(kind, EvidenceKind, "evidence kind")
        status = _validate_enum(status, EvidenceStatus, "evidence status")
        return (
            self.conn.execute(
                "SELECT 1 FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? AND status=?",
                (task_id, sha, kind, status),
            ).fetchone()
            is not None
        )

    def has_bound_evidence(
        self,
        task_id: str,
        sha: str,
        kind: EvidenceKind,
        contract_hash: str,
        status: EvidenceStatus = EvidenceStatus.PASSED,
    ) -> bool:
        task_id = _validate_text(task_id, "task id")
        sha = _validate_text(sha, "candidate sha")
        kind = _validate_enum(kind, EvidenceKind, "evidence kind")
        status = _validate_enum(status, EvidenceStatus, "evidence status")
        contract_hash = _validate_text(contract_hash, "contract hash", 128)
        rows = self.conn.execute(
            "SELECT payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? AND status=?",
            (task_id, sha, kind, status),
        )
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict) and payload.get("contract_hash") == contract_hash:
                return True
        return False

    def bound_evidence_payloads(
        self,
        task_id: str,
        sha: str,
        kind: EvidenceKind,
        contract_hash: str,
        status: EvidenceStatus = EvidenceStatus.PASSED,
    ) -> list[dict[str, Any]]:
        """Payloads of evidence rows bound to this exact task, candidate SHA, kind, status and contract hash."""
        rows = self.conn.execute(
            "SELECT payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? AND status=?",
            (
                _validate_text(task_id, "task id"),
                _validate_text(sha, "candidate sha"),
                _validate_enum(kind, EvidenceKind, "evidence kind"),
                _validate_enum(status, EvidenceStatus, "evidence status"),
            ),
        )
        payloads: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict) and payload.get("contract_hash") == contract_hash:
                payloads.append(payload)
        return payloads

    def advance_task(self, task_id: str, stage: Stage) -> None:
        task_id = _validate_text(task_id, "task id")
        stage = _validate_enum(stage, Stage, "task stage")
        status = TaskStatus.DONE if stage is Stage.DONE else TaskStatus.OPEN
        before = self.conn.execute("SELECT stage, status FROM tasks WHERE id=?", (task_id,)).fetchone()
        now = time.time()
        with self.conn:
            from .provider_operations import OperationRefusal, recovery_problem
            self.conn.execute("UPDATE tasks SET updated_at=updated_at WHERE id=?", (task_id,))
            if problem := recovery_problem(self, task_id=task_id):
                raise OperationRefusal(problem)
            self.conn.execute(
                "UPDATE tasks SET stage=?, status=?, updated_at=? WHERE id=?", (stage, status, now, task_id)
            )
            self.conn.execute("UPDATE claims SET active=0 WHERE task_id=?", (task_id,))
            if before is not None and str(before["stage"]) != str(stage):  # one small event per real transition (efficiency accounting)
                self.conn.execute(
                    "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
                    (str(uuid.uuid4()), "stage.transition", json.dumps({"task_id": task_id, "from": str(before["stage"]), "to": str(stage)}, sort_keys=True), now),
                )
            if before is not None:
                self._record_task_status_transition(
                    task_id, str(before["status"]), str(status), str(stage), "stage.transition", now
                )

    def release_claim(self, claim_id: str) -> None:
        """Deactivate a claim without advancing the task stage, restoring the task to OPEN.

        Used when a provider capacity failure occurs during IMPLEMENT so the task can be
        re-dispatched rather than being stranded with an active claim that will only expire
        after the lease TTL.
        """
        claim_id = _validate_text(claim_id, "claim id")
        row = self.conn.execute(
            "SELECT c.task_id, t.stage, t.status FROM claims c "
            "JOIN tasks t ON t.id=c.task_id WHERE c.id=?",
            (claim_id,),
        ).fetchone()
        if row is None:
            return
        task_id = str(row["task_id"])
        now = time.time()
        with self.conn:
            from .provider_operations import recovery_problem
            self.conn.execute("UPDATE claims SET active=active WHERE id=?", (claim_id,))
            if recovery_problem(self, task_id=task_id) is not None:
                return
            self.conn.execute("UPDATE claims SET active=0 WHERE id=?", (claim_id,))
            self.conn.execute(
                "UPDATE retry_attempts SET state='QUEUED', claim_id=NULL, updated_at=? "
                "WHERE claim_id=? AND state='CLAIMED'",
                (now, claim_id),
            )
            changed = self.conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=? AND status=?",
                (TaskStatus.OPEN, now, task_id, TaskStatus.CLAIMED),
            ).rowcount
            if changed == 1:
                self._record_task_status_transition(
                    task_id,
                    str(TaskStatus.CLAIMED),
                    str(TaskStatus.OPEN),
                    str(row["stage"]),
                    "claim.released",
                    now,
                )

    def latest_execution_for_claim(self, claim_id: str) -> sqlite3.Row | None:
        claim_id = _validate_text(claim_id, "claim id")
        return self.conn.execute(
            "SELECT * FROM executions WHERE claim_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (claim_id,),
        ).fetchone()

    def has_active_claim(self, task_id: str) -> bool:
        task_id = _validate_text(task_id, "task id")
        return self.conn.execute("SELECT 1 FROM claims WHERE task_id=? AND active=1", (task_id,)).fetchone() is not None

    def rebind_task_contract(
        self,
        task_id: str,
        version: int,
        digest: str,
        canonical_json: str,
        candidate_sha: str | None = None,
        *,
        capability_digest: str | None = None,
        capability_json: str | None = None,
    ) -> None:
        """Replace the frozen task contract (and the binding of `candidate_sha`, if any) in one transaction.

        Unlike `bind_task_contract` the first binding does not win here: this is the operator repair path, so the caller
        (recovery.rebind_contract) is responsible for the safety checks and the audit event. Baselines are left untouched.
        """
        task_id = _validate_text(task_id, "task id")
        digest = _validate_text(digest, "contract hash", 128)
        canonical_json = _validate_text(canonical_json, "canonical contract", MAX_CANONICAL_CONTRACT_CHARS)
        if (capability_digest is None) != (capability_json is None):
            raise StoreValidationError("capability policy digest and payload must be supplied together")
        if capability_digest is not None:
            capability_digest = _validate_text(capability_digest, "capability policy hash", 128)
            capability_json = _validate_text(
                capability_json, "canonical capability policy", MAX_CAPABILITY_POLICY_CHARS
            )
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise StoreValidationError("contract version must be a positive integer")
        with self.conn:
            updated = self.conn.execute(
                "UPDATE task_contracts SET version=?, digest=?, canonical_json=? WHERE task_id=?",
                (version, digest, canonical_json, task_id),
            ).rowcount
            if updated == 0:
                baseline = self.task_baseline(task_id)
                if baseline is None:
                    raise StoreValidationError("task has no baseline to bind a contract to")
                self.conn.execute(
                    "INSERT INTO task_contracts VALUES (?, ?, ?, ?, ?, ?)", (task_id, baseline, version, digest, canonical_json, time.time())
                )
            if candidate_sha is not None:
                self.conn.execute(
                    "UPDATE contract_bindings SET version=?, digest=?, canonical_json=? WHERE task_id=? AND candidate_sha=?",
                    (version, digest, canonical_json, task_id, candidate_sha),
                )
            if capability_digest is not None:
                self.conn.execute(
                    "INSERT INTO task_capability_policies(task_id, digest, canonical_json, created_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(task_id) DO UPDATE SET "
                    "digest=excluded.digest, canonical_json=excluded.canonical_json, created_at=excluded.created_at",
                    (task_id, capability_digest, capability_json, time.time()),
                )

    def rebaseline_task(self, task_id: str, baseline_sha: str, candidate_sha: str | None = None) -> None:
        """Move the task baseline (and the frozen contract's and `candidate_sha`'s binding baseline) in one transaction."""
        task_id = _validate_text(task_id, "task id")
        baseline_sha = _validate_text(baseline_sha, "baseline sha")
        with self.conn:
            self.conn.execute(
                "INSERT INTO task_baselines(task_id, baseline_sha, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET baseline_sha=excluded.baseline_sha",
                (task_id, baseline_sha, time.time()),
            )
            self.conn.execute("UPDATE task_contracts SET baseline_sha=? WHERE task_id=?", (baseline_sha, task_id))
            if candidate_sha is not None:
                self.conn.execute(
                    "UPDATE contract_bindings SET baseline_sha=? WHERE task_id=? AND candidate_sha=?", (baseline_sha, task_id, candidate_sha)
                )

    def advance_task_baseline(self, task_id: str, baseline_sha: str, audit_payload: dict[str, Any]) -> int:
        """Move the baseline (and the frozen contract's), restart IMPLEMENT with a fresh remediation budget and record the audit event.

        One transaction: a crash leaves either the old state or the whole move, never a moved baseline with an unfinished stage.
        Candidates, evidence, findings and old contract bindings are not touched. Returns how many remediation attempts were cleared.
        """
        task_id = _validate_text(task_id, "task id")
        baseline_sha = _validate_text(baseline_sha, "baseline sha")
        now = time.time()
        task = self.conn.execute("SELECT stage, status FROM tasks WHERE id=?", (task_id,)).fetchone()
        with self.conn:
            from .provider_operations import OperationRefusal, recovery_problem
            self.conn.execute("UPDATE tasks SET updated_at=updated_at WHERE id=?", (task_id,))
            if problem := recovery_problem(self, task_id=task_id):
                raise OperationRefusal(problem)
            self.conn.execute(
                "INSERT INTO task_baselines(task_id, baseline_sha, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET baseline_sha=excluded.baseline_sha",
                (task_id, baseline_sha, now),
            )
            self.conn.execute("UPDATE task_contracts SET baseline_sha=? WHERE task_id=?", (baseline_sha, task_id))
            cleared = self.conn.execute("UPDATE task_remediations SET cleared=1 WHERE task_id=? AND cleared=0", (task_id,)).rowcount
            self.conn.execute("UPDATE tasks SET stage=?, status=?, updated_at=? WHERE id=?", (Stage.IMPLEMENT, TaskStatus.OPEN, now, task_id))
            self.conn.execute("UPDATE claims SET active=0 WHERE task_id=?", (task_id,))
            if task is not None:
                self._record_task_status_transition(
                    task_id,
                    str(task["status"]),
                    str(TaskStatus.OPEN),
                    str(Stage.IMPLEMENT),
                    "task.baseline_advanced",
                    now,
                )
            for event_type, payload in (
                ("task.baseline_advanced", {**audit_payload, "remediations_cleared": cleared}),
                ("task.advance", {"task_id": task_id, "stage": str(Stage.IMPLEMENT), "reason": "operator advanced the task baseline"}),
            ):
                self.conn.execute(
                    "INSERT INTO audit_events VALUES (?, ?, ?, ?)", (str(uuid.uuid4()), event_type, json.dumps(payload, sort_keys=True), now)
                )
        return int(cleared)

    def contract_bindings_for_task(self, task_id: str) -> list[sqlite3.Row]:
        task_id = _validate_text(task_id, "task id")
        return list(self.conn.execute("SELECT * FROM contract_bindings WHERE task_id=? ORDER BY created_at, rowid", (task_id,)))

    def passed_evidence_for_digest(self, task_id: str, digest: str) -> list[sqlite3.Row]:
        """PASSED evidence rows (any candidate) whose payload is bound to `digest`."""
        task_id = _validate_text(task_id, "task id")
        rows = self.conn.execute(
            "SELECT id, candidate_sha, kind, payload FROM evidence WHERE task_id=? AND status='PASSED' ORDER BY created_at, rowid", (task_id,)
        )
        matched = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
                if isinstance(payload, dict) and payload.get("contract_hash") == digest:
                    matched.append(row)
            except (TypeError, json.JSONDecodeError):
                continue
        return matched

    def block_task(self, task_id: str) -> None:
        task_id = _validate_text(task_id, "task id")
        task = self.conn.execute("SELECT stage, status FROM tasks WHERE id=?", (task_id,)).fetchone()
        now = time.time()
        with self.conn:
            self.conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                (TaskStatus.BLOCKED, now, task_id),
            )
            from .provider_operations import recovery_problem
            if recovery_problem(self, task_id=task_id) is None:
                self.conn.execute("UPDATE claims SET active=0 WHERE task_id=?", (task_id,))
            if task is not None:
                self._record_task_status_transition(
                    task_id,
                    str(task["status"]),
                    str(TaskStatus.BLOCKED),
                    str(task["stage"]),
                    "task.blocked",
                    now,
                )

    def _record_task_status_transition(
        self,
        task_id: str,
        previous_status: str,
        current_status: str,
        stage: str,
        cause: str,
        at: float,
    ) -> None:
        """Record one bounded occurrence for a real durable task-status change."""
        if previous_status == current_status:
            return
        self.conn.execute(
            "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
            (
                str(uuid.uuid4()),
                "task.status_changed",
                json.dumps(
                    {
                        "task_id": task_id,
                        "previous_status": previous_status,
                        "current_status": current_status,
                        "stage": stage,
                        "cause": cause,
                    },
                    sort_keys=True,
                ),
                at,
            ),
        )

    def retire_source_task(
        self,
        source: str,
        source_id: str,
        reason: str,
        payload: dict[str, Any] | None = None,
    ) -> str | None:
        """Block source admission without releasing an existing worker's ownership."""
        source = _validate_text(source, "source")
        source_id = _validate_text(source_id, "source id")
        reason = _validate_text(reason, "source retirement reason", 2000)
        payload = _validate_payload(payload)
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE source=? AND source_id=?",
            (source, source_id),
        ).fetchone()
        if task is None or task["stage"] == Stage.DONE or task["status"] == TaskStatus.DONE:
            return None
        now = time.time()
        details = {
            "task_id": task["id"],
            "source": source,
            "source_id": source_id,
            "reason": reason,
            "previous_stage": task["stage"],
            "previous_status": task["status"],
            **payload,
        }
        with self.conn:
            self.conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                (TaskStatus.BLOCKED, now, task["id"]),
            )
            self._record_task_status_transition(
                str(task["id"]),
                str(task["status"]),
                str(TaskStatus.BLOCKED),
                str(task["stage"]),
                "task.source_retired",
                now,
            )
            # Source eligibility says nothing about whether a worker is still alive.
            # Only the ownership/recovery path may release its claim.
            self.conn.execute(
                "INSERT INTO source_events VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    source,
                    source_id,
                    "inbound",
                    "RETIRED",
                    json.dumps(details, sort_keys=True),
                    now,
                ),
            )
            self.conn.execute(
                "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    "task.source_retired",
                    json.dumps(details, sort_keys=True),
                    now,
                ),
            )
        return str(task["id"])

    def operator_retirement_reason(self, source: str, source_id: str) -> str | None:
        """Reason of the latest audited retirement (`retire_source_task`) unless a later restore reopened the task."""
        row = self.conn.execute(
            "SELECT status, payload FROM source_events WHERE source=? AND source_id=? AND status IN ('RETIRED', 'RESTORED') "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (_validate_text(source, "source"), _validate_text(source_id, "source id")),
        ).fetchone()
        if row is None or row["status"] != "RETIRED":
            return None
        try:
            reason = json.loads(row["payload"]).get("reason")
        except (TypeError, json.JSONDecodeError, AttributeError):
            return None
        return str(reason) if reason else None

    def restore_source_task(
        self,
        source: str,
        source_id: str,
        previous_reason: str,
        payload: dict[str, Any] | None = None,
    ) -> str | None:
        """Return a source-retired task to OPEN when its source becomes runnable again."""
        source = _validate_text(source, "source")
        source_id = _validate_text(source_id, "source id")
        previous_reason = _validate_text(previous_reason, "previous source retirement reason", 2000)
        payload = _validate_payload(payload)
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE source=? AND source_id=?",
            (source, source_id),
        ).fetchone()
        if (
            task is None
            or task["stage"] == Stage.DONE
            or task["status"] == TaskStatus.DONE
            or task["status"] != TaskStatus.BLOCKED
        ):
            return None
        now = time.time()
        details = {
            "task_id": task["id"],
            "source": source,
            "source_id": source_id,
            "previous_reason": previous_reason,
            "previous_stage": task["stage"],
            "previous_status": task["status"],
            **payload,
        }
        with self.conn:
            self.conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                (TaskStatus.OPEN, now, task["id"]),
            )
            self._record_task_status_transition(
                str(task["id"]),
                str(task["status"]),
                str(TaskStatus.OPEN),
                str(task["stage"]),
                "task.source_restored",
                now,
            )
            self.conn.execute(
                "INSERT INTO source_events VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    source,
                    source_id,
                    "inbound",
                    "RESTORED",
                    json.dumps(details, sort_keys=True),
                    now,
                ),
            )
            self.conn.execute(
                "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    "task.source_restored",
                    json.dumps(details, sort_keys=True),
                    now,
                ),
            )
        return str(task["id"])

    def execution_process_identity(self, execution_id: str) -> ProcessIdentity:
        execution_id = _validate_text(execution_id, "execution id")
        row = self.conn.execute("SELECT * FROM executions WHERE id=?", (execution_id,)).fetchone()
        if row is None:
            return ProcessIdentity(pid=None, create_time=None, boot_id=None, executable=None)
        return ProcessIdentity(
            pid=row["pid"],
            create_time=row["process_create_time"],
            boot_id=row["boot_id"],
            executable=row["executable"],
        )

    def has_active_claim_for_execution(self, execution_id: str) -> bool:
        execution_id = _validate_text(execution_id, "execution id")
        execution = self.conn.execute("SELECT * FROM executions WHERE id=?", (execution_id,)).fetchone()
        if execution is None or execution["claim_id"] is None:
            return False
        return (
            self.conn.execute(
                "SELECT 1 FROM claims WHERE id=? AND task_id=? AND active=1",
                (execution["claim_id"], execution["task_id"]),
            ).fetchone()
            is not None
        )

    def recover_stale_execution_claim(self, execution_id: str, reason: str) -> bool:
        execution_id = _validate_text(execution_id, "execution id")
        reason = _validate_text(reason, "recovery reason")
        now = time.time()
        with self.conn:
            from .provider_operations import recovery_problem
            self.conn.execute("UPDATE executions SET updated_at=updated_at WHERE id=?", (execution_id,))
            if recovery_problem(self, execution_id=execution_id) is not None:
                return False
            execution = self.conn.execute(
                "SELECT * FROM executions WHERE id=? AND status=?",
                (execution_id, ExecutionStatus.RUNNING),
            ).fetchone()
            if execution is None or execution["claim_id"] is None or execution_tree_unresolved(execution):
                return False
            claim = self.conn.execute(
                "SELECT * FROM claims WHERE id=? AND task_id=? AND active=1",
                (execution["claim_id"], execution["task_id"]),
            ).fetchone()
            if claim is None:
                return False
            task = self.conn.execute("SELECT * FROM tasks WHERE id=?", (execution["task_id"],)).fetchone()
            if task is None or task["status"] != TaskStatus.CLAIMED or task["stage"] != claim["stage"]:
                return False
            self.conn.execute(
                "UPDATE executions SET status=?, result='recovered_stale', updated_at=? WHERE id=? AND status=?",
                (ExecutionStatus.FAILED, now, execution_id, ExecutionStatus.RUNNING),
            )
            self._record_retry_execution_outcome(execution_id, str(ExecutionStatus.FAILED), now)
            self.conn.execute("UPDATE claims SET active=0 WHERE id=? AND active=1", (claim["id"],))
            self.conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=? AND status=?",
                (TaskStatus.OPEN, now, task["id"], TaskStatus.CLAIMED),
            )
            self._record_task_status_transition(
                str(task["id"]),
                str(TaskStatus.CLAIMED),
                str(TaskStatus.OPEN),
                str(task["stage"]),
                "recovery.stale_claim_released",
                now,
            )
            self.conn.execute(
                "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    "recovery.stale_claim_released",
                    json.dumps(
                        {
                            "task_id": task["id"],
                            "claim_id": claim["id"],
                            "execution_id": execution_id,
                            "stage": task["stage"],
                            "reason": reason,
                        },
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            return True

    def fence_unknown_execution(self, execution_id: str, reason: str) -> bool:
        """Stop waiting on a RUNNING execution whose process identity is UNKNOWN, without claiming it is dead.

        The row becomes status UNKNOWN (never FAILED/orphaned): its history stays truthful, its claim is released so the task can
        continue on a replacement worktree, and nothing it later produces is trusted by StageMesh.
        """
        execution_id = _validate_text(execution_id, "execution id")
        reason = _validate_text(reason, "fence reason")
        now = time.time()
        with self.conn:
            from .provider_operations import recovery_problem
            self.conn.execute("UPDATE executions SET updated_at=updated_at WHERE id=?", (execution_id,))
            if recovery_problem(self, execution_id=execution_id) is not None:
                return False
            execution = self.conn.execute("SELECT * FROM executions WHERE id=? AND status=?", (execution_id, ExecutionStatus.RUNNING)).fetchone()
            if execution is None or execution_tree_unresolved(execution):
                return False
            self.conn.execute(
                "UPDATE executions SET status=?, result=?, updated_at=? WHERE id=? AND status=?",
                (ExecutionStatus.UNKNOWN, "fenced_identity_unknown", now, execution_id, ExecutionStatus.RUNNING),
            )
            self._record_retry_execution_outcome(execution_id, str(ExecutionStatus.UNKNOWN), now)
            if execution["claim_id"] is not None:
                self.conn.execute("UPDATE claims SET active=0 WHERE id=? AND active=1", (execution["claim_id"],))
                changed = self.conn.execute(
                    "UPDATE tasks SET status=?, updated_at=? WHERE id=? AND status=?",
                    (TaskStatus.OPEN, now, execution["task_id"], TaskStatus.CLAIMED),
                ).rowcount
                if changed == 1:
                    task = self.conn.execute(
                        "SELECT stage FROM tasks WHERE id=?", (execution["task_id"],)
                    ).fetchone()
                    if task is not None:
                        self._record_task_status_transition(
                            str(execution["task_id"]),
                            str(TaskStatus.CLAIMED),
                            str(TaskStatus.OPEN),
                            str(task["stage"]),
                            "recovery.unknown_execution_fenced",
                            now,
                        )
            self.conn.execute(
                "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    "recovery.unknown_execution_fenced",
                    json.dumps({"task_id": execution["task_id"], "execution_id": execution_id, "execution_kind": execution["kind"], "reason": reason}, sort_keys=True),
                    now,
                ),
            )
            return True

    def mark_orphan_running_execution_failed(self, execution_id: str, reason: str) -> bool:
        execution_id = _validate_text(execution_id, "execution id")
        reason = _validate_text(reason, "recovery reason")
        now = time.time()
        with self.conn:
            from .provider_operations import recovery_problem
            self.conn.execute("UPDATE executions SET updated_at=updated_at WHERE id=?", (execution_id,))
            if recovery_problem(self, execution_id=execution_id) is not None:
                return False
            execution = self.conn.execute(
                "SELECT * FROM executions WHERE id=? AND status=?",
                (execution_id, ExecutionStatus.RUNNING),
            ).fetchone()
            if execution is None:
                return False
            if execution_tree_unresolved(execution):
                return False
            task = self.conn.execute("SELECT * FROM tasks WHERE id=?", (execution["task_id"],)).fetchone()
            if task is None:
                return False
            updated = self.conn.execute(
                "UPDATE executions SET status=?, result='orphaned', updated_at=? WHERE id=? AND status=?",
                (ExecutionStatus.FAILED, now, execution_id, ExecutionStatus.RUNNING),
            ).rowcount
            if updated != 1:
                return False
            self._record_retry_execution_outcome(execution_id, str(ExecutionStatus.FAILED), now)
            self.conn.execute(
                "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    "recovery.orphan_execution_failed",
                    json.dumps(
                        {
                            "task_id": task["id"],
                            "claim_id": execution["claim_id"],
                            "execution_id": execution_id,
                            "execution_kind": execution["kind"],
                            "reason": reason,
                            "task_stage": task["stage"],
                            "task_status": task["status"],
                        },
                        sort_keys=True,
                    ),
                    now,
                ),
            )
            return True

    def release_inspected_validation_execution(
        self, execution_id: str, task_id: str, operator_audit: dict[str, Any],
    ) -> bool:
        if operator_audit.get("execution_kind") != ExecutionKind.VALIDATION:
            raise StoreValidationError("inspection audit does not match selected validation execution")
        return self.release_inspected_execution_tree(execution_id, task_id, operator_audit)

    def release_inspected_execution_tree(
        self, execution_id: str, task_id: str, operator_audit: dict[str, Any],
    ) -> bool:
        """Explicit inspected release: selected tree/identity and full audit commit together.

        The operator API first refuses a known-live parent and requires inspection.
        Ordinary recovery must use the guarded orphan/fence methods, never this override.
        """
        from .redaction import redact_mapping

        execution_id = _validate_text(execution_id, "execution id")
        task_id = _validate_text(task_id, "task id")
        audit = _validate_payload(operator_audit)
        if (audit.get("task_id") != task_id or audit.get("execution_id") != execution_id
                or audit.get("execution_kind") not in {str(kind) for kind in ExecutionKind}
                or audit.get("operator_action") != "RELEASE_UNKNOWN_EXECUTION"):
            raise StoreValidationError("inspection audit does not match selected execution tree")
        _validate_text(audit.get("reason"), "inspection reason", 2000)
        _validate_text(audit.get("operator"), "inspection operator")
        expected_identity = audit.get("process_identity")
        audit = redact_mapping({**audit, "outcome": "RELEASED_BY_OPERATOR"})
        now = time.time()
        with self.conn:
            # Hold the writer lock across reinspection and mutation: a new child
            # identity cannot publish between this comparison and terminalization.
            self.conn.execute("UPDATE executions SET updated_at=updated_at WHERE id=? AND task_id=?",
                              (execution_id, task_id))
            row = self.conn.execute(
                "SELECT * FROM executions WHERE id=? AND task_id=?", (execution_id, task_id),
            ).fetchone()
            if not execution_tree_unresolved(row):
                return False
            if (str(row["kind"]) != audit.get("execution_kind")
                    or row["process_tree_scope"] != audit.get("process_tree_scope")):
                raise StoreValidationError("inspection audit does not match selected execution tree")
            keys = ("pid", "process_create_time", "boot_id", "executable")
            if row["process_tree_scope"] is not None and not isinstance(expected_identity, dict):
                raise StoreValidationError("inspection requires the selected process identity snapshot")
            if expected_identity is not None and expected_identity != {key: row[key] for key in keys}:
                return False
            if row["process_tree_scope"] is not None:
                from .process_identity import classify_process, process_identity

                saved = ProcessIdentity(row["pid"], row["process_create_time"], row["boot_id"], row["executable"])
                if classify_process(saved, process_identity(saved.pid)) == "LIVE":
                    return False
            changed = self.conn.execute(
                "UPDATE executions SET status='FAILED', result='orphaned', updated_at=? "
                "WHERE id=? AND task_id=? AND status='RUNNING' AND kind=? AND process_tree_scope IS ?",
                (now, execution_id, task_id, row["kind"], row["process_tree_scope"]),
            ).rowcount
            if changed != 1:
                return False
            self._record_retry_execution_outcome(execution_id, str(ExecutionStatus.FAILED), now)
            self.conn.execute("INSERT INTO audit_events VALUES (?, ?, ?, ?)", (
                str(uuid.uuid4()), "recovery.orphan_execution_failed",
                json.dumps({"task_id": task_id, "execution_id": execution_id,
                            "execution_kind": str(row["kind"]), "claim_id": row["claim_id"],
                            "reason": "OPERATOR_RELEASE_UNKNOWN_IDENTITY"}, sort_keys=True), now,
            ))
            self.conn.execute("INSERT INTO audit_events VALUES (?, ?, ?, ?)", (
                str(uuid.uuid4()), "recovery.operator_release_unknown", json.dumps(audit, sort_keys=True), now,
            ))
        return True

    def running_executions(self) -> Iterable[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM executions WHERE status=?", (ExecutionStatus.RUNNING,))

    def cache_source(
        self,
        source: str,
        source_id: str,
        state: dict[str, Any],
        status: str,
        retry_after: float | None = None,
    ) -> None:
        source = _validate_text(source, "source")
        source_id = _validate_text(source_id, "source id")
        state = _validate_payload(state)
        status = _validate_text(status, "source status")
        previous = self.conn.execute(
            "SELECT status FROM source_cache WHERE source=? AND source_id=?",
            (source, source_id),
        ).fetchone()
        now = time.time()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO source_cache VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, source_id) DO UPDATE SET state=excluded.state, status=excluded.status, retry_after=excluded.retry_after, updated_at=excluded.updated_at
                """,
                (source, source_id, json.dumps(state, sort_keys=True), status, retry_after, now),
            )
            if previous is not None and previous["status"] != status:
                self.conn.execute(
                    "INSERT INTO source_events VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(uuid.uuid4()),
                        source,
                        source_id,
                        "inbound",
                        "STATUS_CHANGED",
                        json.dumps(
                            {"previous_status": previous["status"], "current_status": status},
                            sort_keys=True,
                        ),
                        now,
                    ),
                )

    def source_admission_pending(self, source: str, source_id: str | None) -> bool:
        # Presence is fail-closed, including malformed/falsey marker values; successful publication removes it.
        return source_id is not None and "admission_pending" in self.source_state(source, source_id)

    def source_state(self, source: str, source_id: str) -> dict[str, Any]:
        source = _validate_text(source, "source")
        source_id = _validate_text(source_id, "source id")
        row = self.conn.execute(
            "SELECT state FROM source_cache WHERE source=? AND source_id=?",
            (source, source_id),
        ).fetchone()
        if row is None:
            return {}
        try:
            state = json.loads(row["state"])
        except (TypeError, json.JSONDecodeError):
            return {}
        return state if isinstance(state, dict) else {}

    def save_objective(self, objective_id: str, title: str, payload: dict[str, Any]) -> None:
        objective_id = _validate_text(objective_id, "objective id")
        title = _validate_text(title, "objective title")
        payload = _validate_payload(payload)
        now = time.time()
        self.conn.execute(
            """
            INSERT INTO objectives VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET title=excluded.title, payload=excluded.payload, updated_at=excluded.updated_at
            """,
            (objective_id, title, json.dumps(payload, sort_keys=True), now, now),
        )
        self.conn.commit()

    def upsert_worker(
        self,
        *,
        worker_id: str,
        provider: str,
        capabilities: list[str],
        pid: int | None,
        process_create_time: float | None,
        boot_id: str | None,
        executable: str | None,
        heartbeat_at: float,
        lease_expires_at: float,
    ) -> None:
        worker_id = _validate_text(worker_id, "worker id")
        provider = _validate_text(provider, "worker provider")
        if not isinstance(capabilities, list) or not capabilities:
            raise StoreValidationError("worker capabilities must be a non-empty list")
        capabilities = [_validate_text(capability, "worker capability") for capability in capabilities]
        if len(set(capabilities)) != len(capabilities):
            raise StoreValidationError("worker capabilities must be unique")
        boot_id = _validate_optional_text(boot_id, "worker boot id")
        executable = _validate_optional_text(executable, "worker executable", 1000)
        self.conn.execute(
            """
            INSERT INTO workers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                provider=excluded.provider,
                capabilities=excluded.capabilities,
                pid=excluded.pid,
                process_create_time=excluded.process_create_time,
                boot_id=excluded.boot_id,
                executable=excluded.executable,
                heartbeat_at=excluded.heartbeat_at,
                lease_expires_at=excluded.lease_expires_at,
                updated_at=excluded.updated_at
            """,
            (
                worker_id,
                provider,
                json.dumps(capabilities),
                pid,
                process_create_time,
                boot_id,
                executable,
                heartbeat_at,
                lease_expires_at,
                time.time(),
            ),
        )
        self.conn.commit()

    def heartbeat_worker(self, worker_id: str, heartbeat_at: float, lease_expires_at: float) -> None:
        worker_id = _validate_text(worker_id, "worker id")
        self.conn.execute(
            "UPDATE workers SET heartbeat_at=?, lease_expires_at=?, updated_at=? WHERE id=?",
            (heartbeat_at, lease_expires_at, time.time(), worker_id),
        )
        self.conn.commit()

    def workers(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM workers ORDER BY id"))

    def add_source_event(
        self,
        source: str,
        source_id: str,
        direction: str,
        status: str,
        payload: dict[str, Any] | None = None,
    ) -> str:
        source = _validate_text(source, "source")
        source_id = _validate_text(source_id, "source id")
        direction = _validate_text(direction, "source event direction")
        status = _validate_text(status, "source event status")
        payload = _validate_payload(payload)
        event_id = str(uuid.uuid4())
        self.conn.execute(
            "INSERT INTO source_events VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                event_id,
                source,
                source_id,
                direction,
                status,
                json.dumps(payload, sort_keys=True),
                time.time(),
            ),
        )
        self.conn.commit()
        return event_id

    def source_events(self, limit: int = 50) -> list[sqlite3.Row]:
        limit = _validate_limit(limit, "source event limit", 10000)
        return list(
            self.conn.execute(
                "SELECT * FROM source_events ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        )

    def upsert_finding(
        self,
        finding_id: str,
        task_id: str,
        candidate_sha: str,
        severity: str,
        message: str,
        status: str = "OPEN",
    ) -> str:
        finding_id = _validate_text(finding_id, "finding id")
        task_id = _validate_text(task_id, "task id")
        candidate_sha = _validate_text(candidate_sha, "candidate sha")
        severity = _validate_text(severity, "finding severity")
        message = _validate_text(message, "finding message", 2000)
        status = _validate_text(status, "finding status")
        now = time.time()
        self.conn.execute(
            """
            INSERT INTO findings VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                severity=excluded.severity,
                message=excluded.message,
                status=excluded.status,
                updated_at=excluded.updated_at
            """,
            (finding_id, task_id, candidate_sha, severity, message, status, now, now),
        )
        self.conn.commit()
        return finding_id

    def get_finding(self, finding_id: str) -> sqlite3.Row | None:
        finding_id = _validate_text(finding_id, "finding id")
        return self.conn.execute("SELECT * FROM findings WHERE id=?", (finding_id,)).fetchone()

    def close_finding(self, finding_id: str) -> None:
        finding_id = _validate_text(finding_id, "finding id")
        self.conn.execute(
            "UPDATE findings SET status=?, updated_at=? WHERE id=?",
            ("RESOLVED", time.time(), finding_id),
        )
        self.conn.commit()

    def open_findings_for_candidate(self, task_id: str, candidate_sha: str) -> list[sqlite3.Row]:
        task_id = _validate_text(task_id, "task id")
        candidate_sha = _validate_text(candidate_sha, "candidate sha")
        return list(
            self.conn.execute(
                "SELECT * FROM findings WHERE task_id=? AND candidate_sha=? AND status='OPEN' ORDER BY created_at",
                (task_id, candidate_sha),
            )
        )

    def add_remediation_attempt(
        self, finding_id: str, status: str, payload: dict[str, Any] | None = None
    ) -> str:
        finding_id = _validate_text(finding_id, "finding id")
        status = _validate_text(status, "remediation status")
        payload = _validate_payload(payload)
        attempt_id = str(uuid.uuid4())
        self.conn.execute(
            "INSERT INTO remediation_attempts VALUES (?, ?, ?, ?, ?)",
            (attempt_id, finding_id, status, json.dumps(payload, sort_keys=True), time.time()),
        )
        self.conn.commit()
        return attempt_id

    def add_task_remediation(self, task_id: str, stage: str, candidate_sha: str) -> str:
        """Count one remediation against the task/stage budget, independent of candidate SHA."""
        task_id = _validate_text(task_id, "task id")
        stage = _validate_text(stage, "remediation stage")
        candidate_sha = _validate_text(candidate_sha, "candidate sha")
        remediation_id = str(uuid.uuid4())
        with self.conn:
            history = self.conn.execute(
                "SELECT MAX(budget_epoch) AS last_epoch, "
                "SUM(CASE WHEN cleared=0 THEN 1 ELSE 0 END) AS active "
                "FROM task_remediations WHERE task_id=? AND stage=?",
                (task_id, stage),
            ).fetchone()
            last_epoch = history["last_epoch"]
            active = int(history["active"] or 0)
            budget_epoch = 0 if last_epoch is None else int(last_epoch) + (0 if active else 1)
            self.conn.execute(
                "INSERT INTO task_remediations("
                "id, task_id, stage, candidate_sha, budget_epoch, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?)",
                (remediation_id, task_id, stage, candidate_sha, budget_epoch, time.time()),
            )
        return remediation_id

    def task_remediation(self, remediation_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM task_remediations WHERE id=?",
            (_validate_text(remediation_id, "remediation id"),),
        ).fetchone()

    def bind_task_remediation_retry(self, remediation_id: str, retry_event_id: str) -> None:
        """Bind one budget debit to the typed retry row created by its queue audit event."""
        remediation_id = _validate_text(remediation_id, "remediation id")
        retry_event_id = _validate_text(retry_event_id, "retry event id")
        with self.conn:
            if self.conn.execute(
                "SELECT 1 FROM retry_attempts WHERE retry_event_id=?",
                (retry_event_id,),
            ).fetchone() is None:
                raise StoreValidationError("retry event does not have typed retry evidence")
            updated = self.conn.execute(
                "UPDATE task_remediations SET retry_event_id=? "
                "WHERE id=? AND retry_event_id IS NULL",
                (retry_event_id, remediation_id),
            ).rowcount
            if updated != 1:
                raise StoreValidationError("remediation does not exist or is already bound")

    def task_remediation_summary(self, task_id: str) -> dict[str, Any]:
        """Return current and cumulative budget evidence without mutating retry state."""
        task_id = _validate_text(task_id, "task id")
        rows = self.conn.execute(
            "SELECT tr.*, ra.state AS retry_state, ra.claim_id, ra.execution_id "
            "FROM task_remediations tr "
            "LEFT JOIN retry_attempts ra ON ra.retry_event_id=tr.retry_event_id "
            "WHERE tr.task_id=? ORDER BY tr.stage, tr.created_at, tr.rowid",
            (task_id,),
        ).fetchall()
        by_stage: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            by_stage.setdefault(str(row["stage"]), []).append(row)
        stages: list[dict[str, Any]] = []
        for stage, stage_rows in sorted(by_stage.items()):
            active = [row for row in stage_rows if not bool(row["cleared"])]
            latest = stage_rows[-1]
            stages.append(
                {
                    "stage": stage,
                    "current_epoch": int((active[-1] if active else latest)["budget_epoch"]),
                    "epoch_count": len({int(row["budget_epoch"]) for row in stage_rows}),
                    "current_attempts": len(active),
                    "cleared_attempts": len(stage_rows) - len(active),
                    "cumulative_attempts": len(stage_rows),
                    "latest": {
                        "remediation_id": str(latest["id"]),
                        "candidate_sha": str(latest["candidate_sha"]),
                        "budget_epoch": int(latest["budget_epoch"]),
                        "cleared": bool(latest["cleared"]),
                        "retry_event_id": latest["retry_event_id"],
                        "retry_state": latest["retry_state"],
                        "claim_id": latest["claim_id"],
                        "execution_id": latest["execution_id"],
                    },
                }
            )
        return {
            "task_id": task_id,
            "current_attempts": sum(stage["current_attempts"] for stage in stages),
            "cumulative_attempts": len(rows),
            "stages": stages,
        }

    def task_remediation_count(self, task_id: str, stage: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS count FROM task_remediations WHERE task_id=? AND stage=? AND cleared=0",
            (_validate_text(task_id, "task id"), _validate_text(stage, "remediation stage")),
        ).fetchone()
        return int(row["count"])

    def clear_task_remediations(self, task_id: str, stage: str | None = None) -> int:
        task_id = _validate_text(task_id, "task id")
        if stage is None:
            cursor = self.conn.execute("UPDATE task_remediations SET cleared=1 WHERE task_id=? AND cleared=0", (task_id,))
        else:
            cursor = self.conn.execute(
                "UPDATE task_remediations SET cleared=1 WHERE task_id=? AND stage=? AND cleared=0",
                (task_id, _validate_text(stage, "remediation stage")),
            )
        self.conn.commit()
        return int(cursor.rowcount)

    def clear_task_remediation(self, remediation_id: str) -> bool:
        remediation_id = _validate_text(remediation_id, "remediation id")
        cursor = self.conn.execute(
            "UPDATE task_remediations SET cleared=1 WHERE id=? AND cleared=0",
            (remediation_id,),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def latest_task_remediation(self, task_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM task_remediations WHERE task_id=? AND cleared=0 ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (_validate_text(task_id, "task id"),),
        ).fetchone()

    def unblock_task(self, task_id: str) -> bool:
        """Return a BLOCKED task to OPEN and grant a fresh remediation budget; history is retained."""
        task_id = _validate_text(task_id, "task id")
        now = time.time()
        with self.conn:
            updated = self.conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=? AND status=?",
                (TaskStatus.OPEN, now, task_id, TaskStatus.BLOCKED),
            ).rowcount
            if updated != 1:
                return False
            stage = self.conn.execute("SELECT stage FROM tasks WHERE id=?", (task_id,)).fetchone()
            self._record_task_status_transition(
                task_id,
                str(TaskStatus.BLOCKED),
                str(TaskStatus.OPEN),
                str(stage["stage"]) if stage is not None else "",
                "task.unblocked",
                now,
            )
            cleared = self.conn.execute(
                "UPDATE task_remediations SET cleared=1 WHERE task_id=? AND cleared=0", (task_id,)
            ).rowcount
            self.conn.execute(
                "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    "task.unblocked",
                    json.dumps({"task_id": task_id, "remediation_attempts_cleared": cleared}, sort_keys=True),
                    now,
                ),
            )
            return True

    def remediation_attempt_count(self, finding_id: str) -> int:
        finding_id = _validate_text(finding_id, "finding id")
        row = self.conn.execute(
            "SELECT COUNT(*) AS count FROM remediation_attempts WHERE finding_id=?",
            (finding_id,),
        ).fetchone()
        return int(row["count"])

    def enqueue_work(
        self,
        task_id: str,
        stage: str,
        worker_id: str | None,
        candidate_sha: str | None,
        payload: dict[str, Any] | None = None,
    ) -> str:
        task_id = _validate_text(task_id, "task id")
        stage = _validate_enum(stage, Stage, "work packet stage")
        worker_id = _validate_optional_text(worker_id, "work packet worker id")
        candidate_sha = _validate_optional_text(candidate_sha, "work packet candidate sha")
        payload = _validate_payload(payload)
        packet_id = str(uuid.uuid4())
        now = time.time()
        self.conn.execute(
            "INSERT INTO work_packets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                packet_id,
                task_id,
                stage,
                worker_id,
                candidate_sha,
                "QUEUED",
                json.dumps(payload, sort_keys=True),
                now,
                now,
            ),
        )
        self.conn.commit()
        return packet_id

    def claim_work_packets(self, worker_id: str, limit: int = 1, lease_seconds: float = 300) -> list[sqlite3.Row]:
        worker_id = _validate_text(worker_id, "worker id")
        limit = _validate_limit(limit, "work packet claim limit", 100)
        if lease_seconds <= 0:
            raise StoreValidationError("work packet lease seconds must be positive")
        with self.conn:
            now = time.time()
            self.conn.execute(
                """
                UPDATE work_packets
                SET status='QUEUED', worker_id=NULL, updated_at=?
                WHERE status='CLAIMED' AND updated_at < ?
                """,
                (now, now - lease_seconds),
            )
            rows = list(
                self.conn.execute(
                    """
                    SELECT * FROM work_packets
                    WHERE status='QUEUED' AND (worker_id IS NULL OR worker_id=?)
                    ORDER BY created_at
                    LIMIT ?
                    """,
                    (worker_id, limit),
                )
            )
            claimed: list[sqlite3.Row] = []
            for row in rows:
                self.conn.execute(
                    "UPDATE work_packets SET status='CLAIMED', worker_id=?, updated_at=? WHERE id=? AND status='QUEUED'",
                    (worker_id, now, row["id"]),
                )
                claimed_row = self.conn.execute("SELECT * FROM work_packets WHERE id=?", (row["id"],)).fetchone()
                if claimed_row is not None:
                    claimed.append(claimed_row)
            return claimed

    def renew_work_packet(self, packet_id: str, worker_id: str) -> bool:
        packet_id = _validate_text(packet_id, "work packet id")
        worker_id = _validate_text(worker_id, "worker id")
        cursor = self.conn.execute(
            """
            UPDATE work_packets
            SET updated_at=?
            WHERE id=? AND worker_id=? AND status='CLAIMED'
            """,
            (time.time(), packet_id, worker_id),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def ack_work_packet(self, packet_id: str, status: str, payload: dict[str, Any] | None = None) -> bool:
        packet_id = _validate_text(packet_id, "work packet id")
        status = _validate_text(status, "work packet status")
        payload = _validate_payload(payload)
        cursor = self.conn.execute(
            "UPDATE work_packets SET status=?, payload=?, updated_at=? WHERE id=? AND status='CLAIMED'",
            (status, json.dumps(payload, sort_keys=True), time.time(), packet_id),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def work_packets(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM work_packets ORDER BY created_at, id"))

    def work_packet(self, packet_id: str) -> sqlite3.Row | None:
        packet_id = _validate_text(packet_id, "work packet id")
        return self.conn.execute("SELECT * FROM work_packets WHERE id=?", (packet_id,)).fetchone()

    def add_audit_event(self, event_type: str, payload: dict[str, Any] | None = None) -> str:
        event_type = _validate_text(event_type, "audit event type")
        payload = _validate_payload(payload)
        event_id = str(uuid.uuid4())
        now = time.time()
        with self.conn:
            self.conn.execute(
                "INSERT INTO audit_events VALUES (?, ?, ?, ?)",
                (event_id, event_type, json.dumps(payload, sort_keys=True), now),
            )
            kind = RETRY_EVENT_KINDS.get(event_type)
            task_id = payload.get("task_id")
            if (
                kind is not None
                and isinstance(task_id, str)
                and 0 < len(task_id) <= 200
                and self.conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone()
                is not None
            ):
                self.conn.execute(
                    "UPDATE retry_attempts SET state='SUPERSEDED', updated_at=? "
                    "WHERE task_id=? AND state IN ('QUEUED','CLAIMED')",
                    (now, task_id),
                )
                self.conn.execute(
                    "INSERT INTO retry_attempts("
                    "retry_event_id, task_id, kind, state, claim_id, execution_id, created_at, updated_at"
                    ") VALUES (?, ?, ?, 'QUEUED', NULL, NULL, ?, ?)",
                    (event_id, task_id, kind, now, now),
                )
        return event_id

    def _record_retry_execution_outcome(self, execution_id: str, state: str, at: float) -> None:
        """Correlate only the execution explicitly linked when its retry claim started."""
        self.conn.execute(
            "UPDATE retry_attempts SET state=?, updated_at=? "
            "WHERE execution_id=? AND state='RUNNING'",
            (state, at, execution_id),
        )

    def audit_events(self, limit: int = 500) -> list[sqlite3.Row]:
        limit = _validate_limit(limit, "audit event limit", 10000)
        return list(
            self.conn.execute(
                "SELECT * FROM audit_events ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            )
        )

    def task_audit_events(self, event_type: str, task_id: str) -> Iterable[sqlite3.Row]:
        """Stream this task's event history without a global lookback hiding earlier safety decisions."""
        event_type = _validate_text(event_type, "event type")
        task_id = _validate_text(task_id, "task id")
        return self.conn.execute(
            "SELECT * FROM audit_events WHERE event_type=? "
            "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
            "ORDER BY created_at, rowid",
            (event_type, task_id),
        )

    def record_planning_approval(self, receipt: dict[str, Any]) -> str:
        """Append one planning_approval_recorded event; an existing receipt id is never rewritten or duplicated."""
        receipt = _validate_payload(receipt)
        task_id = _validate_text(receipt.get("task_id"), "task id")
        receipt_id = _validate_text(receipt.get("receipt_id"), "receipt id")
        if {"event", "created_at"} & set(receipt):
            raise StoreValidationError("planning approval receipt must not carry event or created_at")
        if any(item.get("receipt_id") == receipt_id for item in self.planning_approval_receipts(task_id)):
            raise StoreValidationError(f"planning approval receipt already exists: {receipt_id}")
        return self.add_audit_event(PLANNING_APPROVAL_EVENT, receipt)

    def planning_approval_receipts(self, task_id: str) -> list[dict[str, Any]]:
        """This task's recorded approvals, oldest first, as the payload plus the event name and an ISO creation time."""
        receipts: list[dict[str, Any]] = []
        for row in self.task_audit_events(PLANNING_APPROVAL_EVENT, task_id):
            try:
                payload = json.loads(row["payload"])
            except ValueError:
                continue
            if isinstance(payload, dict):
                created = datetime.fromtimestamp(float(row["created_at"]), UTC)
                receipts.append(
                    {
                        **payload,
                        "event": str(row["event_type"]),
                        "created_at": created.isoformat().replace("+00:00", "Z"),
                    }
                )
        return receipts

    def active_execution_kinds(self, task_id: str) -> set[str]:
        """Kinds of this task's executions that may still be running (RUNNING, or UNKNOWN until inspected)."""
        task_id = _validate_text(task_id, "task id")
        rows = self.conn.execute(
            "SELECT DISTINCT kind FROM executions WHERE task_id=? AND status IN (?, ?)",
            (task_id, ExecutionStatus.RUNNING, ExecutionStatus.UNKNOWN),
        )
        return {str(row["kind"]) for row in rows}

    def get_retry_state(self, key: str) -> sqlite3.Row | None:
        key = _validate_text(key, "retry key")
        return self.conn.execute("SELECT * FROM retry_state WHERE key=?", (key,)).fetchone()

    def upsert_retry_state(self, key: str, attempts: int, next_attempt_at: float, reason: str) -> None:
        key = _validate_text(key, "retry key")
        if not isinstance(attempts, int) or attempts < 0:
            raise StoreValidationError("retry attempts must be a non-negative integer")
        reason = _validate_text(reason, "retry reason")
        self.conn.execute(
            """
            INSERT INTO retry_state VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                attempts=excluded.attempts,
                next_attempt_at=excluded.next_attempt_at,
                reason=excluded.reason,
                updated_at=excluded.updated_at
            """,
            (key, attempts, next_attempt_at, reason, time.time()),
        )
        self.conn.commit()

    def clear_retry_state(self, key: str) -> None:
        key = _validate_text(key, "retry key")
        self.conn.execute("DELETE FROM retry_state WHERE key=?", (key,))
        self.conn.commit()

    def retry_states(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM retry_state ORDER BY key"))

    def add_external_evidence(
        self,
        kind: str,
        status: str,
        url: str,
        candidate_sha: str | None = None,
        notes: str = "",
    ) -> str:
        kind = _validate_text(kind, "external evidence kind")
        status = _validate_text(status, "external evidence status")
        url = _validate_text(url, "external evidence url", 1000)
        candidate_sha = _validate_optional_text(candidate_sha, "candidate sha")
        notes = _validate_text(notes, "external evidence notes", 2000) if notes else ""
        if candidate_sha is None:
            existing = self.conn.execute(
                """
                SELECT id FROM external_evidence
                WHERE kind=? AND status=? AND url=? AND candidate_sha IS NULL AND notes=?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (kind, status, url, notes),
            ).fetchone()
        else:
            existing = self.conn.execute(
                """
                SELECT id FROM external_evidence
                WHERE kind=? AND status=? AND url=? AND candidate_sha=? AND notes=?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (kind, status, url, candidate_sha, notes),
            ).fetchone()
        if existing:
            return str(existing["id"])
        evidence_id = str(uuid.uuid4())
        self.conn.execute(
            "INSERT INTO external_evidence VALUES (?, ?, ?, ?, ?, ?, ?)",
            (evidence_id, kind, status, url, candidate_sha, notes, time.time()),
        )
        self.conn.commit()
        return evidence_id

    def external_evidence(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM external_evidence ORDER BY created_at DESC"))


def _validate_text(value: str, field: str, max_length: int = 200) -> str:
    if not isinstance(value, str):
        raise StoreValidationError(f"{field} must be a string")
    normalized = value.strip()
    if not normalized:
        raise StoreValidationError(f"{field} must be a non-empty string")
    if len(normalized) > max_length:
        raise StoreValidationError(f"{field} must be {max_length} characters or fewer")
    return normalized


def _validate_optional_text(value: str | None, field: str, max_length: int = 200) -> str | None:
    if value is None:
        return None
    return _validate_text(value, field, max_length)


def _validate_enum(value, enum_type, field: str):
    try:
        return enum_type(value)
    except (TypeError, ValueError) as exc:
        raise StoreValidationError(f"{field} is unsupported: {value}") from exc


def _validate_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise StoreValidationError("persistence payload must be an object")
    return payload


def _validate_limit(limit: int, field: str, maximum: int) -> int:
    if not isinstance(limit, int):
        raise StoreValidationError(f"{field} must be an integer")
    if limit < 1:
        raise StoreValidationError(f"{field} must be at least 1")
    if limit > maximum:
        raise StoreValidationError(f"{field} must be {maximum} or fewer")
    return limit
