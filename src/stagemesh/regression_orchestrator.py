"""Provider-neutral, hermetic regression orchestrator for StageMesh.

Executes test lanes with machine-enforced isolation contracts, reliable process tree
cleanup, live progress streaming, append-only identity-bound journals, and safe resume.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from pathlib import Path

from .test_isolation import RegressionRunLock, WorkerPoolIsolation, kill_process_tree
from .test_taxonomy import (
    FILE_RUNTIME_SECONDS,
    FILE_TIER_MAP,
    TEST_NODEID_OVERRIDES,
    TIER_ISOLATION_CONTRACTS,
    TestTier,
    catalog_digest,
    normalize_test_path,
    policy_fingerprint,
    validate_catalog,
    validate_repository_inventory,
)

ROOT = Path(__file__).resolve().parents[2]
REPORT_SLOWEST_TEST_LIMIT = 50
MAX_LOCAL_WORKERS = 8
TARGET_BATCH_SECONDS = 600.0
# Hosted Windows process and filesystem timings vary substantially between
# runners. Plan native batches with headroom under their hard timeout.
NATIVE_TARGET_BATCH_SECONDS = 300.0
# Hosted run 46920502226, Windows attempt 2, measured the two setup cases.
# The two immutable-workload scenarios use their post-optimization Windows phase timings.
NATIVE_NODE_RUNTIME_SECONDS = {
    "tests/test_workload_preflight.py::test_tool_setup_refuses_workload_changed_by_initial_attempt[False]": 179.0,
    "tests/test_workload_preflight.py::test_tool_setup_refuses_workload_changed_by_initial_attempt[True]": 177.0,
    "tests/test_exact_delivery.py::test_real_frozen_workload_and_contract_bind_external_delivery": 110.60,
    "tests/test_objective_attachment.py::test_real_frozen_workload_is_bound_and_removal_never_becomes_legacy": 33.95,
}
BATCHES_PER_WORKER_AND_TIER = 4
INTEGRATION_BATCHES_PER_WORKER = 8
# Windows essentials timings from hosted run 49961943294, summed over test phases.
# Each sample records the observed node count and total seconds for this profile.
WINDOWS_ESSENTIAL_FILE_TIMINGS: dict[str, tuple[int, float]] = {
    "tests/test_active_gate_stop.py": (14, 9.63),
    "tests/test_bounded_execution.py": (17, 33.90),
    "tests/test_browser_evidence.py": (32, 17.89),
    "tests/test_config_edit.py": (11, 2.93),
    "tests/test_continuous_driver.py": (61, 11.75),
    "tests/test_driver_lifecycle_harness.py": (4, 0.35),
    "tests/test_exact_delivery.py": (1, 86.27),
    "tests/test_gate_cleanup_confirmation.py": (24, 7.15),
    "tests/test_installed_runtime.py": (11, 22.25),
    "tests/test_objective_attachment.py": (1, 25.40),
    "tests/test_objective_delivery.py": (4, 3.50),
    "tests/test_objective_runtime_gates.py": (16, 42.26),
    "tests/test_operator_stop.py": (30, 23.71),
    "tests/test_planning_operation_dispatch.py": (47, 100.63),
    "tests/test_provider_model_pin.py": (26, 3.31),
    "tests/test_provider_operation_dispatch.py": (162, 124.77),
    "tests/test_provider_outage_recovery.py": (58, 68.37),
    "tests/test_pypi_release.py": (3, 12.27),
    "tests/test_regression_architecture_acceptance.py": (51, 38.73),
    "tests/test_research_crash_ownership.py": (2, 2.09),
    "tests/test_review_operation_dispatch.py": (26, 58.54),
    "tests/test_validation_crash_fence.py": (2, 6.20),
    "tests/test_windows_longpaths_and_block_reason.py": (3, 0.78),
    "tests/test_windows_user_installer.py": (7, 19.76),
    "tests/test_workload_preflight.py": (2, 11.76),
    "tests/test_workspace_environment_repair.py": (23, 14.25),
    "tests/test_workspace_ownership.py": (8, 13.38),
}
WINDOWS_ESSENTIAL_BATCH_SECONDS = 95.0
WINDOWS_ESSENTIAL_TIERS = frozenset(
    {TestTier.NATIVE_PLATFORM, TestTier.SERIAL_TIMING}
)


def _bounded_failure_output(value: str, limit: int = 20_000) -> str:
    """Retain both the failure traceback and summary within a journal bound."""
    if len(value) <= limit:
        return value
    marker = f"\n... [{len(value) - limit} characters omitted] ...\n"
    available = limit - len(marker)
    prefix = available // 2
    suffix = available - prefix
    return value[:prefix] + marker + value[-suffix:]


def _popen_session_kwargs() -> dict[str, object]:
    """Separate lane process groups so parent interruption can preserve evidence."""
    if platform.system() == "Windows":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


@dataclass(frozen=True)
class Lane:
    """An execution lane grouping pytest targets with identical isolation contracts."""

    lane_id: str
    tier: TestTier
    parallel_safe: bool
    files: tuple[str, ...]
    timeout_seconds: float
    estimated_seconds: float = 0.0

    def to_dict(self) -> dict:
        contract = TIER_ISOLATION_CONTRACTS[self.tier]
        return {
            "lane_id": self.lane_id,
            "tier": str(self.tier),
            "parallel_safe": self.parallel_safe,
            "files": list(self.files),
            "timeout_seconds": self.timeout_seconds,
            "estimated_seconds": round(self.estimated_seconds, 3),
            "concurrency_group": contract.concurrency_group,
            "max_parallel_workers": contract.max_parallel_workers,
        }


@dataclass
class PytestDuration:
    """One pytest setup/call/teardown timing record."""

    nodeid: str
    phase: str
    duration_seconds: float


@dataclass
class LaneResult:
    """Execution outcome of a single test lane."""

    lane_id: str
    tier: str
    passed: bool
    returncode: int
    duration_seconds: float
    stdout: str
    stderr: str
    worker_id: int
    passed_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0
    subtests_passed: int = 0
    timed_out: bool = False
    error_message: str = ""
    test_durations: tuple[PytestDuration, ...] = ()

    def to_dict(self) -> dict:
        result = asdict(self)
        if self.passed:
            result["stdout"] = ""
            result["stderr"] = ""
        else:
            result["stdout"] = self.stdout[-20_000:]
            result["stderr"] = self.stderr[-20_000:]
        return result


@dataclass(frozen=True)
class RunIdentity:
    """Cryptographically verifiable identity of a regression run."""

    commit_sha: str
    catalog_digest: str
    policy_fingerprint: str
    interpreter: str
    python_version: str
    operating_system: str
    os_release: str
    dependencies_hash: str
    expected_ci_head_sha: str = ""
    tree_state: str = "unknown"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def current(cls, repo_root: Path = ROOT) -> RunIdentity:
        try:
            res = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            commit_sha = res.stdout.strip() if res.returncode == 0 else "unknown_head"
        except (OSError, subprocess.SubprocessError):
            commit_sha = "unknown_head"

        tree_hasher = hashlib.sha256()
        try:
            status = subprocess.run(
                ["git", "status", "--porcelain=v1", "--untracked-files=all"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            diff = subprocess.run(
                ["git", "diff", "--binary", "HEAD", "--"],
                cwd=repo_root,
                capture_output=True,
                check=False,
            )
            status_text = status.stdout if status.returncode == 0 else "status_unavailable"
            tree_hasher.update(status_text.encode("utf-8", errors="replace"))
            tree_hasher.update(diff.stdout if diff.returncode == 0 else b"diff_unavailable")
            for line in status_text.splitlines():
                if not line.startswith("?? "):
                    continue
                path = repo_root / line[3:]
                if path.is_file():
                    tree_hasher.update(line[3:].encode("utf-8", errors="replace"))
                    tree_hasher.update(path.read_bytes())
            tree_state = "clean" if not status_text else f"dirty:{tree_hasher.hexdigest()}"
        except (OSError, subprocess.SubprocessError, UnicodeError):
            tree_state = "unknown"

        # Compute dependencies signature from pyproject.toml
        dep_hasher = hashlib.sha256()
        for dependency_file in ("pyproject.toml", "build_backend.py"):
            path = repo_root / dependency_file
            if path.exists():
                dep_hasher.update(dependency_file.encode("utf-8"))
                dep_hasher.update(path.read_bytes())
        deps_hash = dep_hasher.hexdigest()

        return cls(
            commit_sha=commit_sha,
            catalog_digest=catalog_digest(),
            policy_fingerprint=policy_fingerprint(),
            interpreter=sys.executable,
            python_version=sys.version.split()[0],
            operating_system=platform.system(),
            os_release=platform.release(),
            dependencies_hash=deps_hash,
            expected_ci_head_sha=os.environ.get("STAGEMESH_CI_HEAD_SHA", ""),
            tree_state=tree_state,
        )


def build_default_lanes() -> tuple[Lane, ...]:
    """Build file-granular parallel lanes and explicit bounded serial lanes."""
    tier_files: dict[TestTier, list[str]] = {tier: [] for tier in TestTier}
    for file_path, tier in FILE_TIER_MAP.items():
        tier_files[tier].append(file_path)
    for nodeid, tier in TEST_NODEID_OVERRIDES.items():
        file_path = nodeid.split("::", 1)[0]
        if file_path not in tier_files[tier]:
            tier_files[tier].append(file_path)

    lanes: list[Lane] = []

    prefixes = {
        TestTier.DETERMINISTIC_UNIT: "unit",
        TestTier.COMPONENT_CONTRACT: "component",
        TestTier.INTEGRATION_PROCESS: "integration",
        TestTier.SOAK_FAILURE_INJECTION: "soak",
    }
    for tier, prefix in prefixes.items():
        contract = TIER_ISOLATION_CONTRACTS[tier]
        for index, file_path in enumerate(sorted(tier_files[tier]), start=1):
            lanes.append(
                Lane(
                    lane_id=f"{prefix}-{index:03d}",
                    tier=tier,
                    parallel_safe=contract.parallel_safe,
                    files=(file_path,),
                    timeout_seconds=contract.timeout_seconds,
                )
            )

    # Native platform files are deliberately serialized in one bounded lane.
    native_files = sorted(tier_files[TestTier.NATIVE_PLATFORM])
    if native_files:
        lanes.append(
            Lane(
                lane_id="native-platform-serial",
                tier=TestTier.NATIVE_PLATFORM,
                parallel_safe=False,
                files=tuple(native_files),
                timeout_seconds=TIER_ISOLATION_CONTRACTS[TestTier.NATIVE_PLATFORM].timeout_seconds * len(native_files),
            )
        )

    timing_files = sorted(tier_files[TestTier.SERIAL_TIMING])
    if timing_files:
        contract = TIER_ISOLATION_CONTRACTS[TestTier.SERIAL_TIMING]
        lanes.append(
            Lane(
                lane_id="serial-timing",
                tier=TestTier.SERIAL_TIMING,
                parallel_safe=False,
                files=tuple(timing_files),
                timeout_seconds=contract.timeout_seconds,
            )
        )

    return tuple(lanes)


_PASSED_PATTERN = re.compile(r"(\d+)\s+passed")
_FAILED_PATTERN = re.compile(r"(\d+)\s+failed")
_SKIPPED_PATTERN = re.compile(r"(\d+)\s+skipped")
_SUBTESTS_PATTERN = re.compile(r"(\d+)\s+subtests passed")
_DURATION_PATTERN = re.compile(
    r"^\s*(?P<seconds>\d+(?:\.\d+)?)s\s+"
    r"(?P<phase>setup|call|teardown)\s+"
    r"(?P<nodeid>tests[/\\].+?)\s*$"
)


def parse_pytest_counts(output: str) -> tuple[int, int, int, int]:
    """Extract passed, failed, skipped, and subtest counts from pytest terminal output."""
    passed = 0
    failed = 0
    skipped = 0
    subtests = 0

    passed_match = _PASSED_PATTERN.search(output)
    if passed_match:
        passed = int(passed_match.group(1))

    failed_match = _FAILED_PATTERN.search(output)
    if failed_match:
        failed = int(failed_match.group(1))

    skipped_match = _SKIPPED_PATTERN.search(output)
    if skipped_match:
        skipped = int(skipped_match.group(1))

    subtests_match = _SUBTESTS_PATTERN.search(output)
    if subtests_match:
        subtests = int(subtests_match.group(1))

    return passed, failed, skipped, subtests


def parse_pytest_durations(output: str) -> tuple[PytestDuration, ...]:
    """Extract bounded per-test phase timings from pytest ``--durations=0`` output."""
    durations: list[PytestDuration] = []
    for line in output.splitlines():
        match = _DURATION_PATTERN.match(line)
        if not match:
            continue
        durations.append(
            PytestDuration(
                nodeid=normalize_test_path(match.group("nodeid")),
                phase=match.group("phase"),
                duration_seconds=float(match.group("seconds")),
            )
        )
    return tuple(durations)


def parse_collected_nodeids(output: str) -> tuple[str, ...]:
    """Parse pytest ``--collect-only -q`` output without trusting its summary count."""
    nodeids: list[str] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith(("tests/", "tests\\")) and "::" in line:
            nodeids.append(normalize_test_path(line))
    return tuple(nodeids)



def _pytest_environment(environment: dict[str, str]) -> dict[str, str]:
    """Only repository configuration and fixed argv may select regression tests."""
    return {key: value for key, value in environment.items() if key not in {"PYTEST_ADDOPTS", "PYTEST_PLUGINS"}}


def partition_lanes_into_shards(
    lanes: Sequence[Lane],
    shard_count: int,
    *,
    balance_by_duration: bool = False,
) -> tuple[tuple[Lane, ...], ...]:
    """Partition the exact execution lane union by node count or measured cost."""
    if shard_count < 1:
        raise ValueError(f"shard_count must be >= 1, got {shard_count}")
    if shard_count == 1:
        return (tuple(lanes),)
    lane_order = {lane.lane_id: index for index, lane in enumerate(lanes)}
    if len(lane_order) != len(lanes):
        raise ValueError("duplicate lane_id in execution lanes")
    bins: list[list[Lane]] = [[] for _ in range(shard_count)]
    weights = [0.0] * shard_count
    def _lane_weight(item: Lane) -> float:
        if balance_by_duration and item.files and item.estimated_seconds > 0:
            return item.estimated_seconds
        return float(len(item.files))
    for lane in sorted(lanes, key=lambda item: (-_lane_weight(item), -item.estimated_seconds, item.lane_id)):
        target = min(range(shard_count), key=lambda idx: (weights[idx], idx))
        bins[target].append(lane)
        weights[target] += _lane_weight(lane)
    shards = tuple(
        tuple(sorted(bucket, key=lambda item: lane_order[item.lane_id]))
        for bucket in bins
    )
    flattened = [lane.lane_id for shard in shards for lane in shard]
    if Counter(flattened) != Counter(lane.lane_id for lane in lanes):
        raise ValueError("shard partition does not form an exact disjoint union of lanes")
    return shards


def _canonical_nodeids_sha256(nodeids: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(sorted(nodeids)).encode("utf-8")).hexdigest()


def verify_and_merge_shard_reports(
    report_paths: Sequence[Path],
    *,
    expected_shards: int,
    expected_head_sha: str | None = None,
    expected_identity: RunIdentity | None = None,
    journal_paths: Sequence[Path] | None = None,
    merged_report_path: Path | None = None,
    merged_journal_path: Path | None = None,
) -> dict[str, object]:
    """Fail-closed verification and merge of deterministic regression shard reports.

    Verifies every shard 1..expected_shards passed on the exact same commit, expected CI head,
    catalog, policy, OS, dependencies, and full execution plan, with strictly disjoint nodeids
    whose union matches the full canonical collection count and sorted SHA-256.
    """
    if expected_shards < 1:
        raise ValueError(f"expected_shards must be >= 1, got {expected_shards}")
    if len(report_paths) != expected_shards:
        raise ValueError(
            f"expected {expected_shards} shard report(s), received {len(report_paths)}"
        )
    if journal_paths is not None or merged_journal_path is not None:
        if journal_paths is None or len(journal_paths) != expected_shards:
            received = 0 if journal_paths is None else len(journal_paths)
            raise ValueError(
                f"expected {expected_shards} shard journal(s), received {received}"
            )
        for jpath in journal_paths:
            if not jpath.is_file() or not jpath.read_text(encoding="utf-8").strip():
                raise ValueError(f"missing or empty shard journal: {jpath}")

    reports_by_index: dict[int, dict[str, object]] = {}
    for path in report_paths:
        if not path.is_file():
            raise ValueError(f"missing shard report: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"unreadable shard report {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"shard report {path} is not a JSON object")
        shard_meta = data.get("shard")
        if not isinstance(shard_meta, dict):
            raise ValueError(f"shard report {path} is missing shard metadata")
        idx = shard_meta.get("index")
        cnt = shard_meta.get("count")
        if type(idx) is not int or type(cnt) is not int or cnt != expected_shards or not (1 <= idx <= expected_shards):
            raise ValueError(
                f"shard report {path} has invalid shard coordinates ({idx}/{cnt}, expected 1..{expected_shards})"
            )
        if idx in reports_by_index:
            raise ValueError(f"duplicate shard index {idx} in shard reports")
        reports_by_index[idx] = data

    missing = [idx for idx in range(1, expected_shards + 1) if idx not in reports_by_index]
    if missing:
        raise ValueError(f"missing shard index(es): {missing}")

    ordered = [reports_by_index[idx] for idx in range(1, expected_shards + 1)]
    first = ordered[0]
    first_identity = first.get("identity")
    first_collection = first.get("collection")
    first_shard = first["shard"]
    if not isinstance(first_identity, dict) or not isinstance(first_collection, dict) or not isinstance(first_shard, dict):
        raise ValueError("shard 1 report is missing identity, collection, or shard metadata")

    shared_identity_keys = (
        "commit_sha",
        "catalog_digest",
        "policy_fingerprint",
        "operating_system",
        "dependencies_hash",
        "expected_ci_head_sha",
    )
    required_nonempty_keys = (
        "commit_sha",
        "catalog_digest",
        "policy_fingerprint",
        "operating_system",
        "dependencies_hash",
    )
    for key in required_nonempty_keys:
        val = first_identity.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"shard 1 identity missing required non-empty field {key}")
    if expected_head_sha is not None:
        if not isinstance(expected_head_sha, str) or not expected_head_sha.strip():
            raise ValueError("expected_head_sha must be a non-empty SHA")
        if first_identity.get("expected_ci_head_sha") != expected_head_sha:
            raise ValueError(
                f"shard 1 expected_ci_head_sha {first_identity.get('expected_ci_head_sha')!r} does not match {expected_head_sha!r}"
            )
    if expected_identity is not None:
        exp_dict = expected_identity.to_dict()
        for key in required_nonempty_keys:
            if first_identity.get(key) != exp_dict.get(key):
                raise ValueError(
                    f"shard 1 identity mismatch against gate on {key}: {first_identity.get(key)!r} != {exp_dict.get(key)!r}"
                )

    expected_full_plan = first_shard.get("full_plan_sha256")
    expected_total_count = first_shard.get("total_canonical_count")
    expected_total_sha = first_shard.get("total_canonical_sha256")
    expected_total_sorted_sha = first_shard.get("total_canonical_sorted_sha256")
    if (
        not isinstance(expected_full_plan, str)
        or not expected_full_plan
        or type(expected_total_count) is not int
        or not isinstance(expected_total_sha, str)
        or not expected_total_sha
        or not isinstance(expected_total_sorted_sha, str)
        or not expected_total_sorted_sha
    ):
        raise ValueError("shard 1 report has malformed full-plan or canonical collection metadata")

    all_nodeids: list[str] = []
    seen_nodeids: set[str] = set()
    seen_lane_ids: set[str] = set()
    merged_lanes: list[dict[str, object]] = []
    merged_plan: list[dict[str, object]] = []
    agg_passed = agg_failed = agg_skipped = agg_subtests = 0
    max_wall = 0.0
    sum_wall = 0.0
    shard_summaries: list[dict[str, object]] = []

    for idx, report in enumerate(ordered, start=1):
        ident = report.get("identity")
        shard_meta = report.get("shard")
        counts = report.get("aggregate_counts")
        coverage = report.get("coverage")
        if (
            not isinstance(ident, dict)
            or not isinstance(shard_meta, dict)
            or not isinstance(counts, dict)
            or not isinstance(coverage, dict)
        ):
            raise ValueError(f"shard {idx} report has malformed structure")
        for key in shared_identity_keys:
            if ident.get(key) != first_identity.get(key):
                raise ValueError(
                    f"shard {idx} identity mismatch on {key}: {ident.get(key)!r} != {first_identity.get(key)!r}"
                )
        if shard_meta.get("full_plan_sha256") != expected_full_plan:
            raise ValueError(f"shard {idx} full_plan_sha256 does not match shard 1")
        if (
            shard_meta.get("total_canonical_count") != expected_total_count
            or shard_meta.get("total_canonical_sha256") != expected_total_sha
            or shard_meta.get("total_canonical_sorted_sha256") != expected_total_sorted_sha
        ):
            raise ValueError(f"shard {idx} canonical collection metadata does not match shard 1")
        if report.get("verdict") != "PASSED" or int(report.get("failed_lanes", 1)) != 0 or int(counts.get("failed", 1)) != 0:
            raise ValueError(
                f"shard {idx} did not pass (verdict={report.get('verdict')!r}, failed_lanes={report.get('failed_lanes')!r})"
            )
        if coverage.get("matches") is not True:
            raise ValueError(f"shard {idx} coverage did not match its shard target count")
        shard_nodeids = shard_meta.get("shard_nodeids")
        if not isinstance(shard_nodeids, list) or not all(isinstance(n, str) for n in shard_nodeids):
            raise ValueError(f"shard {idx} missing shard_nodeids list")
        if _canonical_nodeids_sha256(shard_nodeids) != shard_meta.get("shard_nodeids_sha256"):
            raise ValueError(f"shard {idx} shard_nodeids_sha256 mismatch")
        for nodeid in shard_nodeids:
            if nodeid in seen_nodeids:
                raise ValueError(f"duplicate nodeid across shards: {nodeid}")
            seen_nodeids.add(nodeid)
            all_nodeids.append(nodeid)
        report_lanes = report.get("lanes")
        report_plan = report.get("execution_plan")
        expected_lane_count = int(report.get("total_lanes", -1))
        if not isinstance(report_lanes, list) or not isinstance(report_plan, list) or len(report_lanes) != expected_lane_count:
            raise ValueError(f"shard {idx} lanes do not match total_lanes ({expected_lane_count})")
        if shard_nodeids and not report_lanes:
            raise ValueError(f"shard {idx} has nodeids but no lane execution records")
        plan_lane_ids: list[str] = []
        for plan_entry in report_plan:
            if not isinstance(plan_entry, dict):
                raise ValueError(f"shard {idx} execution_plan contains non-object entry")
            plan_lid = plan_entry.get("lane_id")
            if not isinstance(plan_lid, str) or not plan_lid.strip():
                raise ValueError(f"shard {idx} execution_plan entry missing lane_id")
            plan_lane_ids.append(plan_lid)
            merged_plan.append(plan_entry)
        executed_lane_ids: list[str] = []
        for lane_entry in report_lanes:
            if not isinstance(lane_entry, dict) or lane_entry.get("passed") is not True:
                raise ValueError(f"shard {idx} contains non-passing or malformed lane record")
            lid = str(lane_entry.get("lane_id", ""))
            if not lid or lid in seen_lane_ids:
                raise ValueError(f"duplicate or empty lane_id across shards: {lid!r}")
            seen_lane_ids.add(lid)
            executed_lane_ids.append(lid)
            merged_lanes.append(lane_entry)
        if sorted(executed_lane_ids) != sorted(plan_lane_ids):
            raise ValueError(f"shard {idx} executed lanes do not match execution_plan")
        agg_passed += int(counts["passed"])
        agg_failed += int(counts["failed"])
        agg_skipped += int(counts["skipped"])
        agg_subtests += int(counts.get("subtests_passed", 0))
        wall = float(report.get("wall_time_seconds", 0.0))
        max_wall = max(max_wall, wall)
        sum_wall += wall
        shard_summaries.append(
            {
                "index": idx,
                "verdict": report["verdict"],
                "wall_time_seconds": round(wall, 3),
                "lanes": len(report_lanes),
                "nodeids": len(shard_nodeids),
                "passed": int(counts["passed"]),
                "failed": int(counts["failed"]),
                "skipped": int(counts["skipped"]),
            }
        )

    if len(all_nodeids) != expected_total_count:
        raise ValueError(
            f"merged shard nodeid count {len(all_nodeids)} != expected canonical count {expected_total_count}"
        )
    if _canonical_nodeids_sha256(all_nodeids) != expected_total_sorted_sha:
        raise ValueError("merged shard nodeids SHA-256 does not match full canonical sorted collection SHA-256")
    accounted = agg_passed + agg_failed + agg_skipped
    if accounted != expected_total_count:
        raise ValueError(
            f"merged accounted nodeids {accounted} != expected canonical count {expected_total_count}"
        )

    merged_report: dict[str, object] = {
        "identity": first_identity,
        "collection": first_collection,
        "verdict": "PASSED",
        "wall_time_seconds": round(max_wall, 3),
        "total_shard_wall_time_seconds": round(sum_wall, 3),
        "manifest_lanes": int(first.get("manifest_lanes", 0)),
        "total_lanes": len(merged_lanes),
        "execution_plan_sha256": expected_full_plan,
        "execution_plan": sorted(merged_plan, key=lambda item: str(item.get("lane_id", ""))),
        "failed_lanes": 0,
        "aggregate_counts": {
            "passed": agg_passed,
            "failed": agg_failed,
            "skipped": agg_skipped,
            "subtests_passed": agg_subtests,
        },
        "coverage": {
            "accounted_nodeids": accounted,
            "expected_nodeids": expected_total_count,
            "matches": True,
        },
        "shards": shard_summaries,
        "lanes": sorted(merged_lanes, key=lambda item: str(item.get("lane_id", ""))),
    }

    if merged_report_path is not None:
        merged_report_path.parent.mkdir(parents=True, exist_ok=True)
        merged_report_path.write_text(json.dumps(merged_report, indent=2), encoding="utf-8")
    if merged_journal_path is not None:
        merged_journal_path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = [
            json.dumps(
                {
                    "event": "shards_verified",
                    "identity": first_identity,
                    "execution_plan_sha256": expected_full_plan,
                    "expected_shards": expected_shards,
                    "total_canonical_count": expected_total_count,
                    "total_canonical_sha256": expected_total_sha,
                }
            )
        ]
        for jpath in journal_paths:
            if jpath.is_file():
                for raw in jpath.read_text(encoding="utf-8").splitlines():
                    if raw.strip():
                        lines.append(raw.strip())
        merged_journal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return merged_report


class RegressionOrchestrator:
    """Manages full or partial regression execution across isolated lanes."""

    def __init__(
        self,
        lanes: Sequence[Lane] | None = None,
        jobs: int | None = None,
        repo_root: Path = ROOT,
        journal_path: Path | None = None,
        resume: bool = False,
        report_path: Path | None = None,
        selected_tier: str | None = None,
        selected_tiers: Sequence[TestTier] | None = None,
        shard_index: int = 1,
        shard_count: int = 1,
    ) -> None:
        if shard_count < 1 or not (1 <= shard_index <= shard_count):
            raise ValueError(
                f"invalid shard selection {shard_index}/{shard_count} (require 1 <= shard_index <= shard_count)"
            )
        self.shard_index = shard_index
        self.shard_count = shard_count
        self.repo_root = repo_root
        self._authoritative_catalog = lanes is None
        all_lanes = lanes if lanes is not None else build_default_lanes()
        if selected_tier is not None and selected_tiers is not None:
            raise ValueError("selected_tier and selected_tiers are mutually exclusive")
        requested_tiers = (
            frozenset(
                tier
                for tier in TestTier
                if str(tier) == selected_tier or tier.name.lower() == selected_tier.lower()
            )
            if selected_tier is not None
            else frozenset(selected_tiers) if selected_tiers is not None else None
        )
        if requested_tiers is not None and not requested_tiers:
            raise ValueError("regression tier selection must not be empty")
        self.selected_tiers = requested_tiers
        if requested_tiers is not None:
            all_lanes = tuple(lane for lane in all_lanes if lane.tier in requested_tiers)
        self.lanes = tuple(all_lanes)

        max_jobs = min(MAX_LOCAL_WORKERS, max(1, os.cpu_count() or 2))
        self.jobs = max(1, jobs if jobs is not None else max_jobs)
        self.journal_path = journal_path
        self.resume = resume
        self.report_path = report_path
        self.identity = RunIdentity.current(repo_root=self.repo_root)

        self._journal_lock = threading.Lock()
        self._print_lock = threading.Lock()
        self._process_lock = threading.Lock()
        self._active_processes: dict[int, subprocess.Popen[str]] = {}
        self._resumed_records: dict[str, dict[str, object]] = {}
        self._pool_isolation = WorkerPoolIsolation()
        self._run_lock = RegressionRunLock(repo_root)
        self.collection_evidence: dict[str, object] | None = None
        self._canonical_nodeids: tuple[str, ...] = ()
        self._classified_nodeids: dict[str, TestTier] = {}

    def _register_process(self, process: subprocess.Popen[str]) -> None:
        with self._process_lock:
            self._active_processes[process.pid] = process

    def _unregister_process(self, process: subprocess.Popen[str]) -> None:
        with self._process_lock:
            self._active_processes.pop(process.pid, None)

    def _terminate_active_processes(self) -> None:
        with self._process_lock:
            processes = tuple(self._active_processes.values())
        for process in processes:
            if process.poll() is None:
                kill_process_tree(process.pid)

    def _collect_nodeids(self, files: Sequence[str], worker_id: int) -> tuple[str, ...]:
        """Collect exactly ``files`` in a bounded isolated subprocess."""
        context = self._pool_isolation.get_worker_context(worker_id)
        command = [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "--collect-only",
            "-q",
            *files,
        ]
        process = subprocess.Popen(
            command,
            cwd=self.repo_root,
            env=_pytest_environment(context.env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **_popen_session_kwargs(),
        )
        self._register_process(process)
        try:
            stdout, stderr = process.communicate(timeout=300)
        except subprocess.TimeoutExpired as exc:
            kill_process_tree(process.pid)
            process.communicate()
            raise ValueError(f"pytest collection timed out for {len(files)} paths") from exc
        finally:
            self._unregister_process(process)
        if process.returncode != 0:
            detail = (stdout + "\n" + stderr)[-4000:]
            raise ValueError(f"pytest collection failed for {len(files)} paths:\n{detail}")
        nodeids = parse_collected_nodeids(stdout)
        if not nodeids:
            raise ValueError(f"pytest collection returned no nodeids for {len(files)} paths")
        return nodeids

    def _audit_collection(self) -> dict[str, object]:
        """Prove canonical collection has one complete, duplicate-free tier partition."""
        inventory = validate_repository_inventory(self.repo_root) if self._authoritative_catalog else None
        all_files = tuple(sorted({file_path for lane in self.lanes for file_path in lane.files}))
        if not all_files:
            raise ValueError("no regression files selected")
        worker_base = self.jobs + 10
        collected = self._collect_nodeids(all_files, worker_base)
        duplicate_nodeids = sorted(
            nodeid for nodeid, count in Counter(collected).items() if count != 1
        )
        if duplicate_nodeids:
            raise ValueError(f"canonical collection contains duplicate nodeids: {duplicate_nodeids[:5]}")
        classified = validate_catalog(
            collected,
            allow_uncollected_catalog_entries=self.selected_tiers is not None or not self._authoritative_catalog,
        )
        if set(classified) != set(collected) or len(classified) != len(collected):
            missing = sorted(set(collected) - set(classified))
            extra = sorted(set(classified) - set(collected))
            raise ValueError(
                "tier classification differs from canonical collection: "
                f"missing={missing[:5]} extra={extra[:5]}"
            )
        selected_tiers = {lane.tier for lane in self.lanes}
        canonical = tuple(
            nodeid
            for nodeid in collected
            if self.selected_tiers is None or classified[nodeid] in selected_tiers
        )
        classified = {nodeid: classified[nodeid] for nodeid in canonical}
        self._canonical_nodeids = canonical
        self._classified_nodeids = classified

        tier_collections = {
            tier: tuple(nodeid for nodeid in canonical if classified[nodeid] is tier)
            for tier in sorted(set(classified.values()), key=lambda item: item.value)
        }
        combined = tuple(
            nodeid
            for tier in sorted(tier_collections, key=lambda item: item.value)
            for nodeid in tier_collections[tier]
        )
        if Counter(combined) != Counter(canonical):
            missing = sorted((Counter(canonical) - Counter(combined)).elements())
            extra = sorted((Counter(combined) - Counter(canonical)).elements())
            raise ValueError(
                "tier partition differs from canonical collection: "
                f"missing={missing[:5]} extra={extra[:5]}"
            )

        canonical_payload = "\n".join(canonical).encode("utf-8")
        file_counts = Counter(nodeid.split("::", 1)[0] for nodeid in canonical)
        evidence: dict[str, object] = {
            "scope": ("full" if self.selected_tiers is None else "tier_subset") if self._authoritative_catalog else "custom_subset",
            "complete_catalog": self._authoritative_catalog and self.selected_tiers is None,
            "repository_inventory": inventory,
            "selected_tiers": (
                [tier.value for tier in sorted(self.selected_tiers, key=lambda item: item.value)]
                if self.selected_tiers is not None
                else [tier.value for tier in TestTier]
            ),
            "canonical_count": len(canonical),
            "canonical_sha256": hashlib.sha256(canonical_payload).hexdigest(),
            "canonical_nodeids": list(canonical),
            "tier_counts": {
                tier.value: len(tier_collections[tier])
                for tier in sorted(tier_collections, key=lambda item: item.value)
            },
            "duplicate_count": 0,
            "union_matches_canonical": True,
            "file_counts": dict(sorted(file_counts.items())),
        }
        self.collection_evidence = evidence
        return evidence

    def _build_execution_lanes(self) -> tuple[Lane, ...]:
        """Pack audited files into deterministic, worker-balanced execution lanes.

        A pytest process is intentionally the unit of isolation.  The previous
        planner made one process for every twelve node IDs, which turned the
        current catalog into hundreds of short-lived Python processes and made
        Windows process startup part of nearly every test.  This planner keeps
        every file intact, uses the live canonical collection as its weight,
        and creates a bounded number of parallel lanes per worker and tier. Files whose
        measured Windows runtime exceeds the batch target are split into a few
        stable node-ID ranges; the former blanket twelve-test sharding is not
        used. Nonparallel tiers retain serial execution across bounded batches.
        """
        if not self._canonical_nodeids:
            return self.lanes
        by_file: dict[str, list[str]] = {}
        for nodeid in self._canonical_nodeids:
            by_file.setdefault(nodeid.split("::", 1)[0], []).append(nodeid)

        execution: list[Lane] = []
        manifests_by_tier: dict[TestTier, list[Lane]] = {}
        for manifest_lane in self.lanes:
            manifests_by_tier.setdefault(manifest_lane.tier, []).append(manifest_lane)

        prefixes = {
            TestTier.DETERMINISTIC_UNIT: "unit",
            TestTier.COMPONENT_CONTRACT: "component",
            TestTier.INTEGRATION_PROCESS: "integration",
            TestTier.SOAK_FAILURE_INJECTION: "soak",
            TestTier.NATIVE_PLATFORM: "native",
            TestTier.SERIAL_TIMING: "timing",
        }
        canonical_order = {nodeid: index for index, nodeid in enumerate(self._canonical_nodeids)}
        windows_essential = self.selected_tiers == WINDOWS_ESSENTIAL_TIERS
        for tier in sorted(manifests_by_tier, key=lambda item: item.value):
            manifests = manifests_by_tier[tier]
            contract = TIER_ISOLATION_CONTRACTS[tier]
            batch_target = NATIVE_TARGET_BATCH_SECONDS if tier is TestTier.NATIVE_PLATFORM else TARGET_BATCH_SECONDS
            if windows_essential:
                batch_target = WINDOWS_ESSENTIAL_BATCH_SECONDS
            planning_units: list[tuple[str, int, tuple[str, ...], float]] = []
            for manifest in manifests:
                for file_path in manifest.files:
                    file_targets = tuple(by_file.get(file_path, ()))
                    targets = tuple(
                        nodeid
                        for nodeid in file_targets
                        if self._classified_nodeids.get(nodeid, tier) is tier
                    )
                    if not targets:
                        raise ValueError(
                            f"manifest file {file_path} has no canonically collected nodeids for {tier.value}"
                        )
                    measured_targets = (
                        tuple(nodeid for nodeid in targets if nodeid in NATIVE_NODE_RUNTIME_SECONDS)
                        if tier is TestTier.NATIVE_PLATFORM and not windows_essential else ()
                    )
                    planning_units.extend(
                        (file_path, index, (nodeid,), NATIVE_NODE_RUNTIME_SECONDS[nodeid])
                        for index, nodeid in enumerate(measured_targets, start=1)
                    )
                    targets = tuple(nodeid for nodeid in targets if nodeid not in measured_targets)
                    if not targets:
                        continue
                    measured_seconds = FILE_RUNTIME_SECONDS.get(file_path)
                    measured_count = len(file_targets)
                    if windows_essential:
                        sample_count, sample_seconds = WINDOWS_ESSENTIAL_FILE_TIMINGS.get(file_path, (1, 1.0))
                        measured_count = len(targets)
                        measured_seconds = sample_seconds * measured_count / sample_count
                    shard_count = (
                        min(len(targets), max(1, math.ceil(measured_seconds / batch_target)))
                        if measured_seconds is not None
                        else 1
                    )
                    shard_size = math.ceil(len(targets) / shard_count)
                    for shard_index, offset in enumerate(
                        range(0, len(targets), shard_size),
                        start=len(measured_targets) + 1,
                    ):
                        shard = targets[offset : offset + shard_size]
                        weight = (
                            measured_seconds * len(shard) / measured_count
                            if measured_seconds is not None
                            else float(len(shard))
                        )
                        planning_units.append((file_path, shard_index, shard, weight))

            bin_count = (
                min(
                    len(planning_units),
                    max(1, math.ceil(sum(item[3] for item in planning_units) / min(batch_target, contract.timeout_seconds))),
                )
                if not contract.parallel_safe
                else min(
                    min(self.jobs, contract.max_parallel_workers)
                    * (
                        INTEGRATION_BATCHES_PER_WORKER
                        if tier is TestTier.INTEGRATION_PROCESS
                        else BATCHES_PER_WORKER_AND_TIER
                    ),
                    len(planning_units),
                )
            )
            bins: list[list[tuple[str, int, tuple[str, ...], float]]] = [
                [] for _ in range(bin_count)
            ]
            bin_weights = [0.0] * bin_count
            for file_path, shard_index, targets, weight in sorted(
                planning_units,
                key=lambda item: (-item[3], item[0], item[1]),
            ):
                target_bin = min(range(bin_count), key=lambda index: (bin_weights[index], index))
                bins[target_bin].append((file_path, shard_index, targets, weight))
                bin_weights[target_bin] += weight

            for index, packed_files in enumerate(bins, start=1):
                packed_targets = tuple(
                    sorted(
                        (
                            nodeid
                            for _file_path, _shard_index, targets, _weight in packed_files
                            for nodeid in targets
                        ),
                        key=canonical_order.__getitem__,
                    )
                )
                execution.append(
                    Lane(
                        lane_id=f"{prefixes[tier]}-batch-{index:02d}",
                        tier=tier,
                        parallel_safe=contract.parallel_safe,
                        files=packed_targets,
                        timeout_seconds=contract.timeout_seconds,
                        estimated_seconds=bin_weights[index - 1],
                    )
                )
        flattened = tuple(target for lane in execution for target in lane.files)
        if Counter(flattened) != Counter(self._canonical_nodeids):
            raise ValueError("execution lane union does not match canonical collection")
        return tuple(execution)

    @staticmethod
    def _execution_plan_digest(lanes: Sequence[Lane]) -> str:
        payload = [lane.to_dict() for lane in lanes]
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _validate_or_init_journal(
        self,
        execution_lanes: Sequence[Lane] | None = None,
    ) -> set[str]:
        """Validate journal identity if resuming; return set of previously passed lane_ids."""
        current_lanes = tuple(execution_lanes) if execution_lanes is not None else self.lanes
        plan_digest = self._execution_plan_digest(current_lanes)
        if not self.journal_path or not self.journal_path.exists():
            if self.resume:
                raise ValueError(
                    f"Resume requested but journal file '{self.journal_path}' does not exist."
                )
            if self.journal_path:
                self.journal_path.parent.mkdir(parents=True, exist_ok=True)
                self.journal_path.write_text(
                    json.dumps(
                        {
                            "event": "run_initialized",
                            "identity": self.identity.to_dict(),
                            "execution_plan_sha256": plan_digest,
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
            return set()

        if not self.resume:
            raise ValueError(
                f"Journal '{self.journal_path}' already exists; use a new path or pass --resume."
            )

        # Read journal
        lines = [line.strip() for line in self.journal_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if not lines:
            if self.resume:
                raise ValueError("Journal file is empty; cannot resume.")
            return set()

        first = json.loads(lines[0])
        recorded_id = first.get("identity")
        if not recorded_id:
            raise ValueError("Malformed journal: missing run identity in header.")

        mismatches: list[str] = []
        current_dict = self.identity.to_dict()
        for key, curr_val in current_dict.items():
            rec_val = recorded_id.get(key)
            if rec_val != curr_val:
                mismatches.append(f"{key}: recorded '{rec_val}' vs current '{curr_val}'")
        if mismatches:
            raise ValueError(
                "Resume refused: journal identity does not match current run:\n  "
                + "\n  ".join(mismatches)
            )
        recorded_plan_digest = first.get("execution_plan_sha256")
        if recorded_plan_digest != plan_digest:
            raise ValueError(
                "Resume refused: execution plan does not match current lanes: "
                f"recorded '{recorded_plan_digest}' vs current '{plan_digest}'"
            )

        passed_lanes: set[str] = set()
        self._resumed_records.clear()
        for line in lines[1:]:
            record = json.loads(line)
            if record.get("event") == "lane_completed" and record.get("passed") is True:
                lane_id = str(record["lane_id"])
                required_counts = (
                    "passed_count",
                    "failed_count",
                    "skipped_count",
                    "subtests_passed",
                )
                if any(not isinstance(record.get(key), int) for key in required_counts):
                    raise ValueError(
                        f"Malformed journal: passed lane '{lane_id}' is missing integer test counts."
                    )
                duration_records = record.get("test_durations")
                if not isinstance(duration_records, list) or any(
                    not isinstance(item, dict)
                    or not isinstance(item.get("nodeid"), str)
                    or item.get("phase") not in {"setup", "call", "teardown"}
                    or not isinstance(item.get("duration_seconds"), (int, float))
                    for item in duration_records
                ):
                    raise ValueError(
                        f"Malformed journal: passed lane '{lane_id}' is missing valid test durations."
                    )
                passed_lanes.add(lane_id)
                self._resumed_records[lane_id] = record

        return passed_lanes

    def _append_journal(self, event_data: dict) -> None:
        """Atomically append a structured record to the journal file."""
        if not self.journal_path:
            return
        line = json.dumps(event_data) + "\n"
        with self._journal_lock, open(self.journal_path, "a", encoding="utf-8") as f:
            f.write(line)

    def _execute_lane(self, lane: Lane, worker_id: int) -> LaneResult:
        """Run a single lane inside an isolated worker context."""
        ctx = self._pool_isolation.get_worker_context(worker_id)
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-q",
            "--durations=0",
            "--durations-min=0",
            *lane.files,
        ]

        t_start = time.monotonic()
        timed_out = False
        error_msg = ""
        proc: subprocess.Popen[str] | None = None
        argument_file: Path | None = None

        try:
            if os.name == "nt" and len(subprocess.list2cmdline(cmd).encode("utf-16-le")) >= 60000:
                # CreateProcess limits the command line to 32,767 UTF-16 code units.
                # Keep the same lane and target order when its exact node IDs exceed that limit.
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as arguments:
                    argument_file = Path(arguments.name)
                    json.dump(cmd[3:], arguments)
                cmd = [
                    sys.executable, "-c",
                    "import json, pathlib, sys, pytest; "
                    "raise SystemExit(pytest.main(json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))))",
                    str(argument_file),
                ]
            proc = subprocess.Popen(
                cmd,
                cwd=self.repo_root,
                env=_pytest_environment(ctx.env),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **_popen_session_kwargs(),
            )
            self._register_process(proc)
            stdout, stderr = proc.communicate(timeout=lane.timeout_seconds)
            returncode = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            error_msg = f"Lane exceeded timeout of {lane.timeout_seconds:.1f}s"
            if proc:
                kill_process_tree(proc.pid)
                try:
                    stdout, stderr = proc.communicate(timeout=5.0)
                except (OSError, subprocess.SubprocessError):
                    stdout, stderr = "", ""
            else:
                stdout, stderr = "", ""
            returncode = 124
        except (OSError, subprocess.SubprocessError) as exc:
            error_msg = f"Failed to spawn lane subprocess: {exc}"
            stdout, stderr = "", str(exc)
            returncode = 127
            if proc:
                kill_process_tree(proc.pid)
        finally:
            if proc is not None:
                self._unregister_process(proc)
            if argument_file is not None:
                argument_file.unlink(missing_ok=True)

        duration = time.monotonic() - t_start
        passed_count, failed_count, skipped_count, subtests_passed = parse_pytest_counts(stdout + stderr)
        test_durations = parse_pytest_durations(stdout + stderr)
        passed = (returncode == 0) and not timed_out

        result = LaneResult(
            lane_id=lane.lane_id,
            tier=str(lane.tier),
            passed=passed,
            returncode=returncode,
            duration_seconds=duration,
            stdout=stdout,
            stderr=stderr,
            worker_id=worker_id,
            passed_count=passed_count,
            failed_count=failed_count,
            skipped_count=skipped_count,
            subtests_passed=subtests_passed,
            timed_out=timed_out,
            error_message=error_msg,
            test_durations=test_durations,
        )

        journal_record: dict[str, object] = {
            "event": "lane_completed",
            "lane_id": lane.lane_id,
            "tier": str(lane.tier),
            "passed": passed,
            "returncode": returncode,
            "duration_seconds": round(duration, 3),
            "passed_count": passed_count,
            "failed_count": failed_count,
            "skipped_count": skipped_count,
            "subtests_passed": subtests_passed,
            "timed_out": timed_out,
            "test_durations": [asdict(item) for item in test_durations],
        }
        if not passed:
            journal_record["stdout"] = _bounded_failure_output(stdout)
            journal_record["stderr"] = _bounded_failure_output(stderr)
            journal_record["error_message"] = error_msg
        self._append_journal(journal_record)

        return result

    def run(self) -> int:
        """Execute the regression orchestrator."""
        previous_break_handler: object | None = None
        if (
            platform.system() == "Windows"
            and threading.current_thread() is threading.main_thread()
        ):
            previous_break_handler = signal.getsignal(signal.SIGBREAK)

            def interrupt_parent(_signum: int, _frame: object) -> None:
                raise KeyboardInterrupt

            signal.signal(signal.SIGBREAK, interrupt_parent)
        try:
            self._run_lock.acquire()
        except RuntimeError as exc:
            print(f"Orchestrator configuration error: {exc}", file=sys.stderr)
            self._pool_isolation.cleanup()
            if previous_break_handler is not None:
                signal.signal(signal.SIGBREAK, previous_break_handler)
            return 2
        try:
            return self._run_locked()
        finally:
            self._run_lock.release()
            if previous_break_handler is not None:
                signal.signal(signal.SIGBREAK, previous_break_handler)

    def _run_locked(self) -> int:
        """Execute one identity-bound run while holding the repository run lock."""
        t_global_start = time.monotonic()
        try:
            collection = self._audit_collection()
            full_execution_lanes = self._build_execution_lanes()
            full_plan_sha256 = self._execution_plan_digest(full_execution_lanes)
            if self.shard_count > 1:
                shards = partition_lanes_into_shards(
                    full_execution_lanes, self.shard_count,
                    balance_by_duration=self.selected_tiers == WINDOWS_ESSENTIAL_TIERS,
                )
                execution_lanes = shards[self.shard_index - 1]
            else:
                execution_lanes = full_execution_lanes
            passed_from_journal = self._validate_or_init_journal(execution_lanes)
        except ValueError as exc:
            print(f"Orchestrator configuration error: {exc}", file=sys.stderr)
            self._pool_isolation.cleanup()
            return 2

        known_lane_ids = {lane.lane_id for lane in execution_lanes}
        unknown_resumed = sorted(passed_from_journal - known_lane_ids)
        if unknown_resumed:
            print(
                f"Orchestrator configuration error: journal contains unknown lanes: {unknown_resumed[:5]}",
                file=sys.stderr,
            )
            self._pool_isolation.cleanup()
            return 2

        lanes_to_run = [lane for lane in execution_lanes if lane.lane_id not in passed_from_journal]
        total_lanes = len(execution_lanes)
        resumed_count = len(passed_from_journal)

        print(
            f"StageMesh Regression Orchestrator\n"
            f"Commit: {self.identity.commit_sha[:10]} | OS: {self.identity.operating_system} | "
            f"Workers: {self.jobs} | External-process cap: "
            f"{TIER_ISOLATION_CONTRACTS[TestTier.INTEGRATION_PROCESS].max_parallel_workers} | "
            f"Total lanes: {total_lanes} "
            f"(running: {len(lanes_to_run)}, resumed: {resumed_count})\n"
            f"Collection: {collection['canonical_count']} nodeids | "
            f"sha256: {str(collection['canonical_sha256'])[:12]} | exact tier partition\n"
            f"{'='*78}", flush=True
        )

        results: list[LaneResult] = []
        # Pre-populate results for safely resumed lanes with their original counts.
        for lane in execution_lanes:
            if lane.lane_id in passed_from_journal:
                record = self._resumed_records[lane.lane_id]
                results.append(
                    LaneResult(
                        lane_id=lane.lane_id,
                        tier=str(lane.tier),
                        passed=True,
                        returncode=0,
                        duration_seconds=0.0,
                        stdout="[resumed from journal]",
                        stderr="",
                        worker_id=-1,
                        passed_count=int(record["passed_count"]),
                        failed_count=int(record["failed_count"]),
                        skipped_count=int(record["skipped_count"]),
                        subtests_passed=int(record["subtests_passed"]),
                        test_durations=tuple(
                            PytestDuration(
                                nodeid=str(item["nodeid"]),
                                phase=str(item["phase"]),
                                duration_seconds=float(item["duration_seconds"]),
                            )
                            for item in record["test_durations"]
                        ),
                    )
                )

        parallel_lanes = sorted(
            (lane for lane in lanes_to_run if lane.parallel_safe),
            key=lambda lane: len(lane.files),
            reverse=True,
        )
        serial_lanes = [lane for lane in lanes_to_run if not lane.parallel_safe]

        completed_count = resumed_count
        interrupted = False

        def record_result(lane: Lane, result: LaneResult) -> None:
            nonlocal completed_count
            results.append(result)
            completed_count += 1
            status_str = "PASS" if result.passed else "FAIL"
            counts_str = (
                f"{result.passed_count} passed"
                + (f", {result.failed_count} failed" if result.failed_count else "")
                + (f", {result.skipped_count} skipped" if result.skipped_count else "")
            )
            with self._print_lock:
                print(
                    f"[{completed_count:03d}/{total_lanes:03d}] {status_str} "
                    f"tier:{lane.tier.value:<22} lane:{lane.lane_id:<24} "
                    f"({result.duration_seconds:5.1f}s) | {counts_str}",
                    flush=True,
                )

        def unexpected_result(lane: Lane, exc: BaseException) -> LaneResult:
            message = f"Unhandled lane worker error: {type(exc).__name__}: {exc}"
            self._append_journal(
                {
                    "event": "lane_completed",
                    "lane_id": lane.lane_id,
                    "tier": str(lane.tier),
                    "passed": False,
                    "returncode": 125,
                    "duration_seconds": 0.0,
                    "passed_count": 0,
                    "failed_count": 0,
                    "skipped_count": 0,
                    "subtests_passed": 0,
                    "timed_out": False,
                    "error_message": message,
                }
            )
            return LaneResult(
                lane_id=lane.lane_id,
                tier=str(lane.tier),
                passed=False,
                returncode=125,
                duration_seconds=0.0,
                stdout="",
                stderr="",
                worker_id=-1,
                error_message=message,
            )

        try:
            # 1. Execute parallel-safe file lanes.
            if parallel_lanes:
                available_workers_lock = threading.Lock()
                available_workers = list(range(self.jobs))

                def run_worker_task(lane: Lane) -> LaneResult:
                    with available_workers_lock:
                        worker_id = available_workers.pop()
                    try:
                        return self._execute_lane(lane, worker_id)
                    finally:
                        with available_workers_lock:
                            available_workers.append(worker_id)

                pool = ThreadPoolExecutor(max_workers=self.jobs)
                pending_lanes = list(parallel_lanes)
                future_map: dict[Future[LaneResult], Lane] = {}
                active_by_group: Counter[str] = Counter()

                def submit_available() -> None:
                    while pending_lanes and len(future_map) < self.jobs:
                        selected_index = next(
                            (
                                index
                                for index, candidate in enumerate(pending_lanes)
                                if active_by_group[
                                    TIER_ISOLATION_CONTRACTS[candidate.tier].concurrency_group
                                ]
                                < min(
                                    self.jobs,
                                    TIER_ISOLATION_CONTRACTS[candidate.tier].max_parallel_workers,
                                )
                            ),
                            None,
                        )
                        if selected_index is None:
                            return
                        lane = pending_lanes.pop(selected_index)
                        contract = TIER_ISOLATION_CONTRACTS[lane.tier]
                        active_by_group[contract.concurrency_group] += 1
                        future_map[pool.submit(run_worker_task, lane)] = lane

                submit_available()
                try:
                    while future_map:
                        completed, _pending = wait(
                            set(future_map),
                            timeout=0.2,
                            return_when=FIRST_COMPLETED,
                        )
                        for future in completed:
                            lane = future_map.pop(future)
                            contract = TIER_ISOLATION_CONTRACTS[lane.tier]
                            active_by_group[contract.concurrency_group] -= 1
                            try:
                                result = future.result()
                            except Exception as exc:  # noqa: BLE001 - worker boundary becomes evidence
                                result = unexpected_result(lane, exc)
                            record_result(lane, result)
                        submit_available()
                except KeyboardInterrupt:
                    interrupted = True
                    self._terminate_active_processes()
                    for future in future_map:
                        future.cancel()
                finally:
                    pool.shutdown(wait=True, cancel_futures=True)

            # 2. Execute explicitly serial native lanes after parallel work.
            if not interrupted:
                for lane in serial_lanes:
                    try:
                        record_result(lane, self._execute_lane(lane, worker_id=0))
                    except KeyboardInterrupt:
                        interrupted = True
                        self._terminate_active_processes()
                        break
                    except Exception as exc:  # noqa: BLE001 - worker boundary becomes evidence
                        record_result(lane, unexpected_result(lane, exc))
        except KeyboardInterrupt:
            interrupted = True
            self._terminate_active_processes()
        finally:
            self._terminate_active_processes()
            self._pool_isolation.cleanup()

        total_wall_time = time.monotonic() - t_global_start
        failed_results = [r for r in results if not r.passed]

        # Aggregate test counts
        agg_passed = sum(r.passed_count for r in results)
        agg_failed = sum(r.failed_count for r in results)
        agg_skipped = sum(r.skipped_count for r in results)
        agg_subtests = sum(r.subtests_passed for r in results)
        # pytest includes successful subtests in its top-level ``passed`` count. Keep the
        # subtest total as useful evidence, but do not count it a second time for coverage.
        accounted_nodeids = agg_passed + agg_failed + agg_skipped
        shard_nodeids = tuple(nodeid for lane in execution_lanes for nodeid in lane.files)
        expected_nodeids = (
            len(shard_nodeids) if self.shard_count > 1 else int(collection["canonical_count"])
        )
        coverage_matches = accounted_nodeids == expected_nodeids
        test_duration_totals: dict[str, float] = {}
        for result in results:
            for duration in result.test_durations:
                test_duration_totals[duration.nodeid] = (
                    test_duration_totals.get(duration.nodeid, 0.0)
                    + duration.duration_seconds
                )
        slowest_tests = [
            {"nodeid": nodeid, "duration_seconds": round(seconds, 6)}
            for nodeid, seconds in sorted(
                test_duration_totals.items(),
                key=lambda item: (-item[1], item[0]),
            )[:REPORT_SLOWEST_TEST_LIMIT]
        ]

        print(f"\n{'='*78}")
        if interrupted:
            verdict = "INTERRUPTED: active subprocesses terminated and partial evidence preserved"
        elif failed_results:
            print(f"FAILURES DETECTED ({len(failed_results)} failed lanes):\n")
            for r in failed_results:
                print(f"--- FAILED: lane {r.lane_id} ({r.tier}) ---")
                if r.error_message:
                    print(f"Error: {r.error_message}")
                print(r.stdout)
                print(r.stderr)
                print("-" * 50)
            verdict = f"FAILED: {len(failed_results)} of {total_lanes} lanes failed"
        elif not coverage_matches:
            verdict = (
                "FAILED: result accounting does not match canonical collection "
                f"({accounted_nodeids} accounted vs {expected_nodeids} collected)"
            )
        else:
            verdict = f"PASSED: all {total_lanes} lanes passed"

        print(
            f"\n{verdict}\n"
            f"Total Tests: {agg_passed} passed, {agg_skipped} skipped, {agg_subtests} subtests passed\n"
            f"Coverage: {accounted_nodeids}/{expected_nodeids} collected nodeids accounted\n"
            f"Wall clock duration: {total_wall_time:.2f}s ({total_wall_time/60.0:.2f} minutes)\n"
            f"{'='*78}", flush=True
        )

        # Write machine-readable report if requested
        if self.report_path:
            self.report_path.parent.mkdir(parents=True, exist_ok=True)
            report_data = {
                "identity": self.identity.to_dict(),
                "collection": collection,
                "verdict": (
                    "INTERRUPTED"
                    if interrupted
                    else "PASSED"
                    if not failed_results and coverage_matches
                    else "FAILED"
                ),
                "wall_time_seconds": round(total_wall_time, 3),
                "manifest_lanes": len(self.lanes),
                "total_lanes": total_lanes,
                "execution_plan_sha256": self._execution_plan_digest(execution_lanes),
                "execution_plan": [lane.to_dict() for lane in execution_lanes],
                "failed_lanes": len(failed_results),
                "aggregate_counts": {
                    "passed": agg_passed,
                    "failed": agg_failed,
                    "skipped": agg_skipped,
                    "subtests_passed": agg_subtests,
                },
                "coverage": {
                    "accounted_nodeids": accounted_nodeids,
                    "expected_nodeids": expected_nodeids,
                    "matches": coverage_matches,
                },
                "slowest_tests": slowest_tests,
                "lanes": [r.to_dict() for r in sorted(results, key=lambda item: item.lane_id)],
                **(
                    {
                        "shard": {
                            "index": self.shard_index,
                            "count": self.shard_count,
                            "shard_nodeid_count": len(shard_nodeids),
                            "shard_nodeids": list(shard_nodeids),
                            "shard_nodeids_sha256": _canonical_nodeids_sha256(shard_nodeids),
                            "total_canonical_count": int(collection["canonical_count"]),
                            "total_canonical_sha256": str(collection["canonical_sha256"]),
                            "total_canonical_sorted_sha256": _canonical_nodeids_sha256(
                                tuple(nodeid for lane in full_execution_lanes for nodeid in lane.files)
                            ),
                            "full_plan_sha256": full_plan_sha256,
                        }
                    }
                    if self.shard_count > 1
                    else {}
                ),
            }
            self.report_path.write_text(json.dumps(report_data, indent=2), encoding="utf-8")

        if interrupted:
            return 130
        return 1 if failed_results or not coverage_matches else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", "-j", type=int, help="Number of concurrent worker subprocesses")
    parser.add_argument("--tier", choices=[t.value for t in TestTier] + ["full"], default="full", help="Filter by tier")
    parser.add_argument(
        "--profile",
        choices=("full", "windows-essential"),
        default="full",
        help="Run complete coverage or the explicit Windows native/timing platform subset",
    )
    parser.add_argument("--journal", type=Path, help="Path to append-only incremental journal")
    parser.add_argument("--resume", action="store_true", help="Resume passed lanes from matching journal")
    parser.add_argument("--report", type=Path, help="Path for machine-readable JSON outcome evidence")
    parser.add_argument("--shard-index", type=int, default=1, help="1-based deterministic shard index")
    parser.add_argument("--shard-count", type=int, default=1, help="Total number of disjoint shards")
    parser.add_argument(
        "--verify-shards",
        nargs="+",
        type=Path,
        help="Verify and merge completed shard report JSON files (fail-closed)",
    )
    parser.add_argument("--expected-shards", type=int, help="Expected shard count for --verify-shards")
    parser.add_argument("--shard-journals", nargs="*", type=Path, default=None, help="Optional shard journal paths to merge")
    parser.add_argument("--merged-report", type=Path, help="Destination path for merged shard report JSON")
    parser.add_argument("--merged-journal", type=Path, help="Destination path for merged shard journal JSONL")
    args = parser.parse_args(argv)

    if args.verify_shards:
        expected = args.expected_shards if args.expected_shards is not None else len(args.verify_shards)
        try:
            merged = verify_and_merge_shard_reports(
                args.verify_shards,
                expected_shards=expected,
                expected_head_sha=os.environ.get("STAGEMESH_CI_HEAD_SHA", ""),
                expected_identity=RunIdentity.current(),
                journal_paths=args.shard_journals,
                merged_report_path=args.merged_report,
                merged_journal_path=args.merged_journal,
            )
        except ValueError as exc:
            print(f"SHARD_VERIFICATION_FAILED: {exc}", file=sys.stderr)
            return 1
        counts = merged["aggregate_counts"]
        cov = merged["coverage"]
        print(
            f"SHARDS VERIFIED ({expected}/{expected}): "
            f"{counts['passed']} passed, {counts['failed']} failed, {counts['skipped']} skipped | "
            f"coverage {cov['accounted_nodeids']}/{cov['expected_nodeids']} | "
            f"max shard wall {merged['wall_time_seconds']}s"
        )
        return 0

    if args.tier != "full" and args.profile != "full":
        parser.error("--tier and a non-full --profile are mutually exclusive")
    tier_filter = None if args.tier == "full" else args.tier
    profile_tiers = WINDOWS_ESSENTIAL_TIERS if args.profile == "windows-essential" else None
    orchestrator = RegressionOrchestrator(
        jobs=args.jobs,
        journal_path=args.journal,
        resume=args.resume,
        report_path=args.report,
        selected_tier=tier_filter,
        selected_tiers=profile_tiers,
        shard_index=args.shard_index,
        shard_count=args.shard_count,
    )
    return orchestrator.run()


if __name__ == "__main__":
    raise SystemExit(main())
