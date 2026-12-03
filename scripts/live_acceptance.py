from __future__ import annotations

# The executable adds the checkout source path before importing StageMesh.
# ruff: noqa: E402

import argparse
import json
import math
import sys
import urllib.error
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stagemesh.config import load_config
from stagemesh.domain import ExecutionKind, ExecutionStatus
from stagemesh.github import GitHubClient, UrlLibGitHubTransport
from stagemesh.persistence import Store
from stagemesh.provider_operations import OperationRefusal, _history
from stagemesh.providers import ProviderValidationError, adapters_from_config


def provider_execution_status(root: Path, provider: str) -> str:
    """Report recorded subprocess execution, independent of success or account identity."""
    db = root / ".stagemesh" / "stagemesh.sqlite3"
    if not db.is_file():
        return "NOT_PROVEN"
    with closing(Store(db)) as store:
        rows = store.conn.execute(
            """
            SELECT id, kind
            FROM executions
            WHERE lower(actor)=lower(?)
              AND kind IN (?, ?)
              AND status IN (?, ?)
              AND pid IS NOT NULL
            """,
            (
                provider,
                ExecutionKind.IMPLEMENTATION,
                ExecutionKind.REVIEW,
                ExecutionStatus.SUCCEEDED,
                ExecutionStatus.FAILED,
            ),
        ).fetchall()
        needs_launch_receipt: set[str] = set()
        # Recovery setup uses a pseudo-actor that can collide with a configured provider.
        setup_actor = provider.lower().endswith(":tool-recovery-setup")
        for row in rows:
            process = store.execution_process_identity(row["id"])
            if not (
                process.is_known
                and type(process.pid) is int and process.pid > 0
                and isinstance(process.create_time, (int, float))
                and math.isfinite(process.create_time) and process.create_time > 0
                and isinstance(process.boot_id, str) and process.boot_id.strip()
                and isinstance(process.executable, str) and process.executable.strip()
            ):
                continue
            # Ordinary implementation rows record the child. Review and setup
            # rows can record the StageMesh owner before launching any child.
            if row["kind"] == ExecutionKind.IMPLEMENTATION and not setup_actor:
                return "PROVEN"
            needs_launch_receipt.add(row["id"])
        if needs_launch_receipt and _bound_child_launch_recorded(store, needs_launch_receipt):
            return "PROVEN"
    return "NOT_PROVEN"


def _bound_child_launch_recorded(store: Store, execution_ids: set[str]) -> bool:
    try:
        history = _history(store)
    except OperationRefusal:
        return False
    launched = {row["intent_digest"] for row in history if row["event"] == "process"}
    terminal = {
        row["intent_digest"] for row in history
        if row["event"] == "terminal" and row["status"] in {ExecutionStatus.SUCCEEDED, ExecutionStatus.FAILED}
    }
    return any(
        row["execution_id"] in execution_ids
        and row["inputs"]["role"] in {"IMPLEMENT", "REVIEW_NORMAL", "REVIEW_ADVERSE"}
        and row["digest"] in launched and row["digest"] in terminal
        for row in history if row["event"] == "intent"
    )


def live_acceptance_checks(root: Path = ROOT) -> list[dict[str, str]]:
    config = load_config(root)
    checks: list[dict[str, str]] = []
    if config.github.configured:
        client = GitHubClient(
            config.github.owner or "",
            config.github.repo or "",
            UrlLibGitHubTransport(config.github.token),
        )
        try:
            result = client.list_open_issues()
        except (TimeoutError, urllib.error.URLError):
            # Live acceptance is an evidence report. A transport failure is UNKNOWN,
            # never a traceback and never proof that GitHub is working.
            github_status = "UNKNOWN"
        else:
            github_status = result.status
            if github_status not in {"OK", "UNKNOWN", "STALE"}:
                raise AssertionError(result)
        checks.append({"name": "github", "status": github_status})
        checks.append({"name": "github:sync", "status": "NOT_PROVEN"})
    else:
        checks.append({"name": "github", "status": "NOT_CONFIGURED"})
        checks.append({"name": "github:sync", "status": "NOT_CONFIGURED"})
    try:
        adapters = adapters_from_config(config)
    except ProviderValidationError:
        checks.append({"name": "provider:config", "status": "INVALID"})
        return checks
    for adapter in adapters:
        checks.append({"name": f"provider:{adapter.name}", "status": adapter.check_capacity()})
        checks.append(
            {
                "name": f"provider:{adapter.name}:execution",
                "status": provider_execution_status(root, adapter.name),
            }
        )
    return checks


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    checks = live_acceptance_checks()
    status = "FAIL" if any(check["status"] == "INVALID" for check in checks) else "PASS"
    if args.json:
        print(json.dumps({"status": status, "checks": checks}, indent=2, sort_keys=True))
        return 0 if status == "PASS" else 1
    print("\n".join(f"{check['name']}: {check['status']}" for check in checks))
    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
