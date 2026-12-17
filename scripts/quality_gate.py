"""Fail-closed StageMesh repository quality gate.

This runner is intentionally deterministic and provider-independent. It checks
only the exact Git range supplied by CI or StageMesh validation, records the
policy hash and tool output, and treats missing tools, invalid policy, crashes,
timeouts, and non-zero results as failures.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import platform
import subprocess
import sys
import tempfile
import tokenize
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stagemesh.capability_preservation import (  # noqa: E402
    CAPABILITIES_BOOTSTRAP_SHA,
    CAPABILITIES_PATH,
    CapabilityPreservationError,
    load_capability_registry,
    verify_capability_preservation,
)
from stagemesh.quality_policy import QualityPolicyError, load_quality_policy  # noqa: E402


class QualityGateFailure(RuntimeError):
    pass


@dataclass(frozen=True)
class ChangeSet:
    base: str | None
    head: str
    changed: tuple[str, ...]
    added: tuple[str, ...]


def _git(*args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-1200:]
        raise QualityGateFailure(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.strip()


def _parse_name_status(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    changed: list[str] = []
    added: list[str] = []
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) < 2:
            raise QualityGateFailure(f"unrecognized git name-status row: {line!r}")
        status = fields[0]
        path = fields[-1].replace("\\", "/")
        changed.append(path)
        if status.startswith("A"):
            added.append(path)
    return tuple(dict.fromkeys(changed)), tuple(dict.fromkeys(added))


def _changes(mode: str, base_arg: str | None, head_arg: str | None) -> ChangeSet:
    if mode == "fast":
        changed, added = _parse_name_status(_git("diff", "--cached", "--name-status", "-M", "--diff-filter=ACMR"))
        return ChangeSet(None, _git("rev-parse", "HEAD"), changed, added)
    base = base_arg or os.environ.get("STAGEMESH_QUALITY_BASE_SHA") or os.environ.get("STAGEMESH_CI_BASE_SHA")
    head = head_arg or os.environ.get("STAGEMESH_QUALITY_HEAD_SHA") or os.environ.get("STAGEMESH_CI_HEAD_SHA") or "HEAD"
    if not base and mode == "commit":
        base = _git("merge-base", "HEAD", "refs/remotes/origin/main", check=False) or _git(
            "rev-parse", "HEAD^"
        )
    if not base or base == "0" * 40:
        raise QualityGateFailure("an exact non-zero base SHA is required for commit-bound quality checks")
    resolved_base = _git("rev-parse", "--verify", f"{base}^{{commit}}")
    resolved_head = _git("rev-parse", "--verify", f"{head}^{{commit}}")
    changed, added = _parse_name_status(
        _git("diff", "--name-status", "-M", "--diff-filter=ACMR", resolved_base, resolved_head)
    )
    return ChangeSet(resolved_base, resolved_head, changed, added)


def _python_files(paths: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(path for path in paths if path.endswith(".py") and (ROOT / path).is_file())


def _source_files(paths: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(path for path in _python_files(paths) if path.startswith(("src/", "scripts/")))


def _type_escape_findings(paths: tuple[str, ...]) -> list[str]:
    findings: list[str] = []
    for relative in _python_files(paths):
        text = (ROOT / relative).read_text(encoding="utf-8")
        try:
            tree = ast.parse(text, filename=relative)
        except SyntaxError as exc:
            findings.append(f"{relative}:{exc.lineno or 1}: syntax error: {exc.msg}")
            continue
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT and "# type: ignore" in token.string:
                findings.append(
                    f"{relative}:{token.start[0]}: type: ignore requires an audited exception"
                )
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "typing":
                for name in node.names:
                    if name.name in {"Any", "cast"}:
                        findings.append(
                            f"{relative}:{node.lineno}: typing.{name.name} requires an audited boundary adapter"
                        )
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id == "typing" and node.attr in {"Any", "cast"}:
                    findings.append(
                        f"{relative}:{node.lineno}: typing.{node.attr} requires an audited boundary adapter"
                    )
    return findings


def _run(
    command: list[str], label: str, timeout: int = 300, *, env: dict[str, str] | None = None
) -> dict[str, object]:
    try:
        result = subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise QualityGateFailure(f"{label} could not complete: {exc}") from exc
    record: dict[str, object] = {
        "name": label,
        "command": command,
        "returncode": result.returncode,
        "stdout_tail": result.stdout[-4000:],
        "stderr_tail": result.stderr[-4000:],
    }
    if result.returncode != 0:
        detail = (result.stdout + "\n" + result.stderr).strip()[-4000:]
        raise QualityGateFailure(f"{label} failed (exit {result.returncode})\n{detail}")
    return record


def _static_checks(changes: ChangeSet, complexity_max: int) -> list[dict[str, object]]:
    changed = _python_files(changes.changed)
    if not changed:
        return []
    records = [
        _run(
            [
                sys.executable,
                "-m",
                "ruff",
                "check",
                "--select",
                "E4,E7,E9,F,B",
                "--output-format",
                "concise",
                *changed,
            ],
            "ruff-static",
        )
    ]
    added = _python_files(changes.added)
    if added:
        records.append(
            _run(
                [
                    sys.executable,
                    "-m",
                    "ruff",
                    "check",
                    "--select",
                    "C90",
                    "--config",
                    f"lint.mccabe.max-complexity={complexity_max}",
                    "--output-format",
                    "concise",
                    *added,
                ],
                "ruff-added-file-complexity",
            )
        )
    escapes = _type_escape_findings(changes.added)
    if escapes:
        raise QualityGateFailure("new Python code contains unapproved type escape hatches:\n" + "\n".join(escapes))
    return records


def _type_checks(changes: ChangeSet, strict_modules: tuple[str, ...]) -> list[dict[str, object]]:
    targets = tuple(
        dict.fromkeys(
            path
            for path in (*strict_modules, *_source_files(changes.added))
            if (ROOT / path).is_file()
        )
    )
    if not targets:
        raise QualityGateFailure("strict type target set is empty")
    return [
        _run(
            [
                sys.executable,
                "-m",
                "mypy",
                "--strict",
                "--follow-imports=skip",
                "--warn-unreachable",
                "--show-error-codes",
                *targets,
            ],
            "mypy-strict",
        )
    ]


def _dead_code_checks(changes: ChangeSet, confidence: int) -> list[dict[str, object]]:
    targets = _source_files(changes.added)
    if not targets:
        return []
    return [
        _run(
            [sys.executable, "-m", "vulture", *targets, "--min-confidence", str(confidence)],
            "vulture-added-source",
        )
    ]


def _head_matches_checkout(changes: ChangeSet) -> bool:
    parents = _git("rev-list", "--parents", "-n", "1", "HEAD").split()
    if not parents:
        return False
    checked_out = parents[0]
    if changes.head == checked_out:
        return True
    # Only GitHub pull_request synthetic merge checkouts may differ from changes.head,
    # and only when HEAD is a 2-parent merge of the exact base and PR head SHAs.
    return (
        os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
        and changes.base is not None
        and changes.base != changes.head
        and len(parents) == 3
        and set(parents[1:]) == {changes.base, changes.head}
    )


def _evidence_base(changes: ChangeSet, registry: str) -> str:
    base = changes.base
    if not base or base == changes.head:
        base = _git("rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
    if base == changes.head:
        # Protected main accepts merge commits, whose first parent is the previous main.
        base = _git("rev-parse", "--verify", f"{changes.head}^1")
    if _git("ls-tree", base, "--", registry):
        return base
    _git("merge-base", "--is-ancestor", CAPABILITIES_BOOTSTRAP_SHA, changes.head)
    return CAPABILITIES_BOOTSTRAP_SHA


def _capability_preservation_check(changes: ChangeSet) -> dict[str, object]:
    if not _head_matches_checkout(changes):
        raise QualityGateFailure(
            f"capability preservation requires checked-out HEAD to match requested head ({changes.head})"
        )
    candidate_path = ROOT / CAPABILITIES_PATH
    if not candidate_path.is_file():
        raise QualityGateFailure(f"{CAPABILITIES_PATH.as_posix()} is missing")
    try:
        candidate_registry = load_capability_registry(candidate_path.read_text(encoding="utf-8"))
        registry = CAPABILITIES_PATH.as_posix()
        evidence_base = _evidence_base(changes, registry)
        base_registry = load_capability_registry(_git("show", f"{evidence_base}:{registry}"))
        base_files = set(_git(
            "ls-tree", "-r", "--name-only", evidence_base, "--", "tests", "conftest.py", "pyproject.toml",
        ).splitlines())


        def read_base_test(path: str) -> str | None:
            if path in base_files:
                return _git("show", f"{evidence_base}:{path}")
            return None

        result = verify_capability_preservation(
            ROOT,
            base_registry=base_registry,
            candidate_registry=candidate_registry,
            approved_disposition_digest=None,
            read_base_test=read_base_test,
        )
        targets = sorted({
            target for cap in candidate_registry.capabilities
            if cap.status == "active" and platform.system().lower() in cap.platforms
            for target in (*cap.positive_targets, *cap.negative_targets)
        })
        return {
            **result, "evidence_base_sha": evidence_base,
            "evidence_base_is_candidate": evidence_base == changes.head, "platform_targets": targets,
        }
    except (OSError, CapabilityPreservationError) as exc:
        raise QualityGateFailure(str(exc)) from exc


def _validate_evidence_execution(report_path: Path, targets: set[str]) -> int:
    try:
        report = ET.parse(report_path)
    except (OSError, ET.ParseError) as exc:
        raise QualityGateFailure("capability pytest evidence is unavailable") from exc
    passed: set[str] = set()
    cases = list(report.iter("testcase"))
    for case in cases:
        location = case.get("file", "").replace(chr(92), "/")
        target = f"{location}::{case.get('name', '').split('[', 1)[0]}"
        if target not in targets or any(case.find(tag) is not None for tag in ("skipped", "failure", "error")):
            raise QualityGateFailure(f"capability target did not pass: {target}")
        passed.add(target)
    if passed != targets:
        raise QualityGateFailure(f"capability targets were not executed: {sorted(targets - passed)}")
    return len(cases)


def _execute_capability_evidence(preservation: dict[str, object]) -> dict[str, object]:
    targets = preservation["platform_targets"]
    if not isinstance(targets, list) or not targets or not all(isinstance(target, str) for target in targets):
        raise QualityGateFailure("capability test selection is empty or invalid for this platform")
    environment = {
        key: value for key, value in os.environ.items() if key not in {"PYTEST_ADDOPTS", "PYTEST_PLUGINS"}
    }
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    # Load the installed pytest before adding the exact checkout source to its import path.
    pytest_from_checkout = (
        "import sys; import pytest; sys.path.insert(0, sys.argv.pop(1)); "
        "raise SystemExit(pytest.main(sys.argv[1:]))"
    )
    with tempfile.TemporaryDirectory(prefix="stagemesh-capability-") as directory:
        receipt = Path(directory) / "pytest.xml"
        record = _run(
            [
                sys.executable, "-I", "-c", pytest_from_checkout, str(ROOT / "src"),
                "-c", str(ROOT / "pyproject.toml"), "--rootdir", str(ROOT),
                "-q", "-o", "junit_family=xunit1",
                "--junitxml", str(receipt), *targets,
            ],
            "capability-test-evidence",
            env=environment,
        )
        record["passed_cases"] = _validate_evidence_execution(receipt, set(targets))
        return record


def run(mode: str, base: str | None, head: str | None) -> dict[str, object]:
    policy = load_quality_policy(ROOT)
    if policy is None:
        raise QualityGateFailure(".stagemesh/quality-policy.json is missing")
    expected_policy = os.environ.get("STAGEMESH_QUALITY_POLICY_SHA256")
    if expected_policy and expected_policy != policy.digest:
        raise QualityGateFailure(
            "quality policy hash differs from the trusted validation plan; refusing stale or modified configuration"
        )
    changes = _changes(mode, base, head)
    records: list[dict[str, object]] = []
    preservation: dict[str, object] | None = None
    selected = "static" if mode == "fast" else mode
    if selected in {"static", "ci", "commit"}:
        records.extend(_static_checks(changes, policy.complexity_max))
    if selected in {"types", "ci", "commit"}:
        records.extend(_type_checks(changes, policy.strict_modules))
    if selected in {"dead-code", "ci", "commit"}:
        records.extend(_dead_code_checks(changes, policy.dead_code_min_confidence))
    if selected in {"ci", "commit"}:
        preservation = _capability_preservation_check(changes)
    if mode == "ci" and preservation is not None:
        records.append(_execute_capability_evidence(preservation))
    return {
        "schema": "stagemesh.quality-gate/1",
        "status": "PASS",
        "mode": mode,
        "base_sha": changes.base,
        "candidate_sha": changes.head,
        "policy_id": policy.policy_id,
        "policy_hash": policy.digest,
        "changed_files": list(changes.changed),
        "added_files": list(changes.added),
        "commands": records,
        "capability_preservation": preservation,
        "limits": {
            "complexity_max": policy.complexity_max,
            "dead_code_min_confidence": policy.dead_code_min_confidence,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("fast", "static", "types", "dead-code", "commit", "ci"), required=True)
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    try:
        report = run(args.mode, args.base, args.head)
    except (QualityGateFailure, QualityPolicyError) as exc:
        print(f"QUALITY_GATE_FAILED: {exc}", file=sys.stderr)
        return 1
    encoded = json.dumps(report, indent=2, sort_keys=True)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
