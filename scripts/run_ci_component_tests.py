"""Execute only immutable pytest targets from an audited StageMesh CI plan."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stagemesh.ci_validation_plan import (  # noqa: E402
    CI_VALIDATION_CONTRACT,
    COMPONENT,
    audited_pytest_targets,
    ci_validation_policy_fingerprint,
)
from stagemesh.test_isolation import WorkerPoolIsolation  # noqa: E402
from stagemesh.validation_components import PROVIDER_READINESS_TEST_GROUPS  # noqa: E402

MAX_PLAN_BYTES = 1024 * 1024
SUPPORTED_OS = frozenset({"windows", "linux", "portable"})


def load_targets(path: Path, os_name: str) -> tuple[str, ...]:
    """Validate a bounded plan and return allowlisted targets for this OS."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("CI plan must be a regular non-symlink file")
    if path.stat().st_size > MAX_PLAN_BYTES:
        raise ValueError("CI plan exceeds the bounded size limit")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise TypeError("CI plan root must be an object")
    if payload.get("contract") != CI_VALIDATION_CONTRACT:
        raise ValueError("CI plan contract is unsupported")
    if payload.get("policy_fingerprint") != ci_validation_policy_fingerprint():
        raise ValueError("CI plan policy fingerprint is stale or invalid")
    if payload.get("mode") != COMPONENT:
        raise ValueError("CI component runner requires component mode")
    required_os = payload.get("required_os")
    if (
        not isinstance(required_os, list)
        or not required_os
        or any(item not in SUPPORTED_OS for item in required_os)
    ):
        raise ValueError("CI plan required_os is invalid")
    if os_name not in required_os and "portable" not in required_os:
        return ()
    direct = payload.get("direct_test_targets")
    dependent = payload.get("dependent_test_targets")
    if not isinstance(direct, list) or not direct or not isinstance(dependent, list):
        raise ValueError("CI component plan must contain direct and dependent target lists")
    targets = tuple(dict.fromkeys((*direct, *dependent)))
    allowed = audited_pytest_targets()
    if any(not isinstance(target, str) or target not in allowed for target in targets):
        raise ValueError("CI plan contains a target outside the immutable component allowlist")
    return targets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--os", choices=("windows", "linux"), required=True)
    args = parser.parse_args(argv)
    try:
        targets = load_targets(args.plan, args.os)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(f"component validation refused: {exc}", file=sys.stderr)
        return 2
    if not targets:
        print(f"component validation not required on {args.os}; no coverage claimed")
        return 0
    readiness_targets = {target for group in PROVIDER_READINESS_TEST_GROUPS for target in group}
    if args.os == "windows" and set(targets) == readiness_targets:
        return run_windows_readiness_groups()
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *targets],
        cwd=ROOT,
        check=False,
    )
    return int(result.returncode)


def run_windows_readiness_groups() -> int:
    """Run the exact audited groups in separate Windows worker environments."""
    isolation = WorkerPoolIsolation()
    try:
        contexts = [isolation.get_worker_context(index) for index in range(len(PROVIDER_READINESS_TEST_GROUPS))]
        with ThreadPoolExecutor(max_workers=len(contexts)) as pool:
            jobs = [
                pool.submit(subprocess.run, [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *group],
                            cwd=ROOT, env=context.env, check=False)
                for group, context in zip(PROVIDER_READINESS_TEST_GROUPS, contexts, strict=True)
            ]
            results = [job.result().returncode for job in jobs]
        return next((int(code) for code in results if code), 0)
    finally:
        isolation.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
