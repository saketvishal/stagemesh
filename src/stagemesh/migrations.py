from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


MIGRATIONS = [
    Migration(
        2,
        "migration audit log",
        """
        CREATE TABLE IF NOT EXISTS migration_audit (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at REAL NOT NULL
        );
        """,
    ),
    Migration(
        3,
        "append-only evidence records",
        """
        CREATE TABLE IF NOT EXISTS evidence_new (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(id),
            candidate_sha TEXT NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        INSERT OR IGNORE INTO evidence_new(id, task_id, candidate_sha, kind, status, payload, created_at)
            SELECT id, task_id, candidate_sha, kind, status, payload, created_at FROM evidence;
        DROP TABLE evidence;
        ALTER TABLE evidence_new RENAME TO evidence;
        """,
    ),
    Migration(
        4,
        "execution actor and result",
        """
        ALTER TABLE executions ADD COLUMN actor TEXT;
        ALTER TABLE executions ADD COLUMN result TEXT;
        """,
    ),
    Migration(
        5,
        "explicit subprocess tree authority",
        "ALTER TABLE executions ADD COLUMN process_tree_scope TEXT;",
    ),
    Migration(
        6,
        "frozen task capability policy",
        """
        CREATE TABLE IF NOT EXISTS task_capability_policies (
            task_id TEXT PRIMARY KEY REFERENCES tasks(id),
            digest TEXT NOT NULL,
            canonical_json TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        """,
    ),
    Migration(
        7,
        "durable retry execution correlation",
        """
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
        """,
    ),
    Migration(
        8,
        "remediation budget epochs and retry correlation",
        """
        ALTER TABLE task_remediations ADD COLUMN budget_epoch INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE task_remediations ADD COLUMN retry_event_id TEXT;
        """,
    ),
    Migration(
        9,
        "retire leaked provider acceptance task",
        """
        UPDATE tasks
        SET stage='DONE', status='DONE', updated_at=CAST(strftime('%s', 'now') AS REAL)
        WHERE source='provider-acceptance' AND (stage!='DONE' OR status!='DONE');
        """,
    ),
    Migration(
        10,
        "audit event type lookup",
        "CREATE INDEX IF NOT EXISTS audit_events_by_type ON audit_events(event_type);",
    ),
]


def latest_schema_version() -> int:
    """Highest version ``apply_migrations`` records after the base schema inserts version 1."""
    return max((migration.version for migration in MIGRATIONS), default=1)


def apply_migrations(conn: sqlite3.Connection) -> int:
    current = current_schema_version(conn)
    for migration in MIGRATIONS:
        if migration.version <= current:
            continue
        if migration.version == 5:
            _apply_tree_scope_migration(conn, migration)
            current = current_schema_version(conn)
            continue
        if migration.version == 8:
            _apply_task_remediation_epoch_migration(conn, migration)
            current = current_schema_version(conn)
            continue
        conn.executescript(migration.sql)
        now = time.time()
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (migration.version, now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO migration_audit(version, name, applied_at) VALUES (?, ?, ?)",
            (migration.version, migration.name, now),
        )
        current = migration.version
    _repair_legacy_task_baselines(conn)
    return current_schema_version(conn)


def current_schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()
    return int(row["version"] or 0)


def _repair_legacy_task_baselines(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(task_baselines)")}
    if "baseline_sha" in columns or "commit_sha" not in columns:
        return
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS task_baselines_new (
            task_id TEXT PRIMARY KEY REFERENCES tasks(id),
            baseline_sha TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        INSERT OR IGNORE INTO task_baselines_new(task_id, baseline_sha, created_at)
            SELECT task_id, commit_sha, created_at FROM task_baselines WHERE commit_sha IS NOT NULL;
        DROP TABLE task_baselines;
        ALTER TABLE task_baselines_new RENAME TO task_baselines;
        """
    )


def _apply_tree_scope_migration(conn: sqlite3.Connection, migration: Migration) -> None:
    """Serialize v4 upgrades and recover an interrupted column/version publication."""
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if current_schema_version(conn) < migration.version:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(executions)")}
            if "process_tree_scope" not in columns:
                conn.execute(migration.sql)
            now = time.time()
            conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (?, ?)", (migration.version, now))
            conn.execute("INSERT OR IGNORE INTO migration_audit VALUES (?, ?, ?)",
                         (migration.version, migration.name, now))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _apply_task_remediation_epoch_migration(conn: sqlite3.Connection, migration: Migration) -> None:
    """Publish the retry-ledger columns idempotently for fresh and interrupted upgrades."""
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if current_schema_version(conn) < migration.version:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(task_remediations)")}
            if "budget_epoch" not in columns:
                conn.execute(
                    "ALTER TABLE task_remediations ADD COLUMN budget_epoch INTEGER NOT NULL DEFAULT 0"
                )
            if "retry_event_id" not in columns:
                conn.execute("ALTER TABLE task_remediations ADD COLUMN retry_event_id TEXT")
            now = time.time()
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations VALUES (?, ?)",
                (migration.version, now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO migration_audit VALUES (?, ?, ?)",
                (migration.version, migration.name, now),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
