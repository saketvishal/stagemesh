"""Fail-closed accepted-capability preservation verification.

Compares the trusted base capability registry (loaded from Git base revision)
against the candidate registry and candidate test/workflow tree so previously
accepted StageMesh capabilities cannot silently disappear, be skipped, turned
into no-ops, swapped for unrelated tests, or self-authorized for removal.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

CAPABILITIES_PATH = Path(".stagemesh/accepted-capabilities.json")
CAPABILITIES_SCHEMA_VERSION = 1
# Reviewed composition of #986, #987 and #988 for the initial registry rollout.
CAPABILITIES_BOOTSTRAP_SHA = "0fb82d4cb0ebb3fd86c114fa0537203420add11a"
VALID_STATUSES = frozenset({"active", "replaced", "retired"})
VALID_PLATFORMS = frozenset({"linux", "windows"})
_SKIP_MARKERS = frozenset({"skip", "skipif", "xfail"})
_ASSERT_CALL_NAMES = frozenset({"raises", "assert_raises", "fail"})
_TOP_KEYS = frozenset({"schema_version", "registry_id", "capabilities"})
_CAP_KEYS = frozenset(
    {
        "id",
        "area",
        "introduced_by",
        "observable_behavior",
        "positive_targets",
        "negative_targets",
        "platforms",
        "status",
        "disposition",
    }
)
_DISP_KEYS = frozenset({"reason", "approval", "replacement_id"})
_APPROVAL_KEYS = frozenset({"approver_id", "decision_ref"})


class CapabilityPreservationError(ValueError):
    """Raised when accepted-capability preservation cannot be proven."""


@dataclass(frozen=True)
class CapabilityDisposition:
    reason: str
    approver_id: str
    decision_ref: str
    replacement_id: str | None = None


@dataclass(frozen=True)
class AcceptedCapability:
    capability_id: str
    area: str
    introduced_by: str
    observable_behavior: str
    positive_targets: tuple[str, ...]
    negative_targets: tuple[str, ...]
    platforms: tuple[str, ...]
    status: str
    disposition: CapabilityDisposition | None = None


@dataclass(frozen=True)
class CapabilityRegistry:
    schema_version: int
    registry_id: str
    capabilities: tuple[AcceptedCapability, ...]
    digest: str

    def by_id(self) -> dict[str, AcceptedCapability]:
        return {cap.capability_id: cap for cap in self.capabilities}


def _check_keys(obj: dict[str, object], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise CapabilityPreservationError(f"{label} has unsupported field(s): {', '.join(unknown)}")


def _nonempty_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CapabilityPreservationError(f"{label} must be a non-empty string")
    return value.strip()


def _nonempty_str_tuple(value: object, label: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise CapabilityPreservationError(f"{label} must be a list of non-empty strings")
    items = tuple(item.strip() for item in value)
    if not allow_empty and not items:
        raise CapabilityPreservationError(f"{label} must not be empty")
    if len(set(items)) != len(items):
        raise CapabilityPreservationError(f"{label} must not contain duplicates")
    return items


def _strict_loads(raw_text: str) -> object:
    def _no_dupes(pairs: list[tuple[str, object]]) -> dict[str, object]:
        out: dict[str, object] = {}
        for key, value in pairs:
            if key in out:
                raise CapabilityPreservationError(f"duplicate JSON key: {key!r}")
            out[key] = value
        return out

    def _no_constant(token: str) -> object:
        raise CapabilityPreservationError(f"non-standard JSON constant: {token!r}")

    try:
        return json.loads(raw_text, object_pairs_hook=_no_dupes, parse_constant=_no_constant)
    except CapabilityPreservationError:
        raise
    except ValueError as exc:
        raise CapabilityPreservationError(f"accepted-capabilities registry is invalid JSON: {exc}") from exc


def _parse_disposition(raw: object, status: str, cap_id: str) -> CapabilityDisposition | None:
    if status == "active":
        if raw is not None:
            raise CapabilityPreservationError(f"{cap_id}: active capability must not set disposition")
        return None
    if not isinstance(raw, dict):
        raise CapabilityPreservationError(f"{cap_id}: {status} capability requires disposition object")
    _check_keys(raw, _DISP_KEYS, f"{cap_id}.disposition")
    reason = _nonempty_str(raw.get("reason"), f"{cap_id}.disposition.reason")
    approval = raw.get("approval")
    if not isinstance(approval, dict):
        raise CapabilityPreservationError(f"{cap_id}: disposition requires approval object")
    _check_keys(approval, _APPROVAL_KEYS, f"{cap_id}.disposition.approval")
    approver_id = _nonempty_str(approval.get("approver_id"), f"{cap_id}.disposition.approval.approver_id")
    decision_ref = _nonempty_str(approval.get("decision_ref"), f"{cap_id}.disposition.approval.decision_ref")
    rep_raw = raw.get("replacement_id")
    replacement_id = _nonempty_str(rep_raw, f"{cap_id}.disposition.replacement_id") if rep_raw is not None else None
    if status == "replaced" and replacement_id is None:
        raise CapabilityPreservationError(f"{cap_id}: replaced capability requires disposition.replacement_id")
    return CapabilityDisposition(
        reason=reason,
        approver_id=approver_id,
        decision_ref=decision_ref,
        replacement_id=replacement_id,
    )


def _parse_capability(raw: object, index: int) -> AcceptedCapability:
    if not isinstance(raw, dict):
        raise CapabilityPreservationError(f"capabilities[{index}] must be an object")
    cap_id = _nonempty_str(raw.get("id"), f"capabilities[{index}].id")
    _check_keys(raw, _CAP_KEYS, cap_id)
    status = _nonempty_str(raw.get("status"), f"{cap_id}.status")
    if status not in VALID_STATUSES:
        raise CapabilityPreservationError(f"{cap_id}: unsupported status {status!r}")
    platforms = _nonempty_str_tuple(raw.get("platforms"), f"{cap_id}.platforms")
    if any(plat not in VALID_PLATFORMS for plat in platforms):
        raise CapabilityPreservationError(f"{cap_id}: unsupported platform in {platforms!r}")
    allow_empty = status != "active"
    return AcceptedCapability(
        capability_id=cap_id,
        area=_nonempty_str(raw.get("area"), f"{cap_id}.area"),
        introduced_by=_nonempty_str(raw.get("introduced_by"), f"{cap_id}.introduced_by"),
        observable_behavior=_nonempty_str(raw.get("observable_behavior"), f"{cap_id}.observable_behavior"),
        positive_targets=_nonempty_str_tuple(
            raw.get("positive_targets"), f"{cap_id}.positive_targets", allow_empty=allow_empty
        ),
        negative_targets=_nonempty_str_tuple(
            raw.get("negative_targets"), f"{cap_id}.negative_targets", allow_empty=allow_empty
        ),
        platforms=platforms,
        status=status,
        disposition=_parse_disposition(raw.get("disposition"), status, cap_id),
    )


def load_capability_registry(raw_text: str) -> CapabilityRegistry:
    """Strictly parse and digest a capability preservation registry JSON document."""
    parsed = _strict_loads(raw_text)
    if not isinstance(parsed, dict):
        raise CapabilityPreservationError("accepted-capabilities registry must be a JSON object")
    _check_keys(parsed, _TOP_KEYS, "accepted-capabilities")
    version = parsed.get("schema_version")
    if type(version) is not int or version != CAPABILITIES_SCHEMA_VERSION:
        raise CapabilityPreservationError(f"schema_version must be {CAPABILITIES_SCHEMA_VERSION}")
    registry_id = _nonempty_str(parsed.get("registry_id"), "registry_id")
    raw_caps = parsed.get("capabilities")
    if not isinstance(raw_caps, list) or not raw_caps:
        raise CapabilityPreservationError("capabilities must be a non-empty list")
    capabilities = tuple(_parse_capability(item, idx) for idx, item in enumerate(raw_caps))
    by_id = {cap.capability_id: cap for cap in capabilities}
    if len(by_id) != len(capabilities):
        raise CapabilityPreservationError("capabilities contains duplicate id entries")
    for cap in capabilities:
        if cap.status == "replaced" and cap.disposition is not None:
            rep = by_id.get(cap.disposition.replacement_id or "")
            if rep is None or rep.status != "active":
                raise CapabilityPreservationError(
                    f"{cap.capability_id}: replacement_id {cap.disposition.replacement_id!r} must reference an active capability"
                )
    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return CapabilityRegistry(version, registry_id, capabilities, digest)


def _expr_has_skip_marker(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Attribute) and child.attr.casefold() in _SKIP_MARKERS:
            return True
        if isinstance(child, ast.Name) and child.id.casefold() in _SKIP_MARKERS:
            return True
    return False


def _module_has_skip_pytestmark(tree: ast.Module) -> bool:
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            if "pytestmark" in names and _expr_has_skip_marker(stmt.value):
                return True
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.target.id == "pytestmark" and stmt.value is not None and _expr_has_skip_marker(stmt.value):
                return True
    return False


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return ""


def _is_nontrivial_assert(node: ast.Assert) -> bool:
    if isinstance(node.test, ast.Constant) and bool(node.test.value):
        return False
    return True


def _stmts_always_terminate(stmts: list[ast.stmt]) -> bool:
    for stmt in stmts:
        if _stmt_always_terminates(stmt):
            return True
    return False


def _stmt_always_terminates(stmt: ast.stmt) -> bool:
    if isinstance(stmt, (ast.Return, ast.Raise)):
        return True
    if isinstance(stmt, ast.If):
        if isinstance(stmt.test, ast.Constant) and bool(stmt.test.value):
            return _stmts_always_terminate(stmt.body)
        if stmt.orelse:
            return _stmts_always_terminate(stmt.body) and _stmts_always_terminate(stmt.orelse)
    return False


def _stmts_have_meaningful_assertion(stmts: list[ast.stmt]) -> bool:
    for stmt in stmts:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            return False
        if _stmt_directly_asserts(stmt):
            return True
        if _compound_has_assertion(stmt):
            return True
        if _stmt_always_terminates(stmt):
            return False
    return False


def _stmt_directly_asserts(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Assert):
        return _is_nontrivial_assert(stmt)
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        name = _call_name(stmt.value)
        return name in _ASSERT_CALL_NAMES or name.startswith(("_assert", "assert_"))
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            if isinstance(item.context_expr, ast.Call) and _call_name(item.context_expr) in _ASSERT_CALL_NAMES:
                return True
    return False


def _compound_has_assertion(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.If):
        if isinstance(stmt.test, ast.Constant):
            branch = stmt.body if bool(stmt.test.value) else stmt.orelse
            return _stmts_have_meaningful_assertion(branch)
        return _stmts_have_meaningful_assertion(stmt.body) or _stmts_have_meaningful_assertion(stmt.orelse)
    if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
        return _stmts_have_meaningful_assertion(stmt.body) or _stmts_have_meaningful_assertion(stmt.orelse)
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return _stmts_have_meaningful_assertion(stmt.body)
    if isinstance(stmt, ast.Try):
        return (
            _stmts_have_meaningful_assertion(stmt.body)
            or any(_stmts_have_meaningful_assertion(h.body) for h in stmt.handlers)
            or _stmts_have_meaningful_assertion(stmt.orelse)
            or _stmts_have_meaningful_assertion(stmt.finalbody)
        )
    return False


def _body_has_meaningful_assertion(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return _stmts_have_meaningful_assertion(func.body)


def _body_calls_skip(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for child in ast.walk(func):
        if isinstance(child, ast.Call) and _call_name(child).casefold() in {"skip", "xfail"}:
            return True
    return False


def _find_test_function(tree: ast.Module, func_name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            return node
    return None


def inspect_pytest_target(repo_root: Path, target: str) -> list[str]:
    """Verify a ``path::test_func`` target exists, is not skipped/disabled, and is not a no-op."""
    if "::" not in target:
        return [f"target {target!r} must use 'path::test_function' format"]
    rel_str, func_name = target.split("::", 1)
    rel_path = PurePosixPath(rel_str.replace("\\", "/"))
    if rel_path.is_absolute() or ".." in rel_path.parts or not func_name.startswith("test_"):
        return [f"target {target!r} has invalid path or test function name"]
    file_path = repo_root / Path(*rel_path.parts)
    if not file_path.is_file():
        return [f"target {target!r}: test file {rel_str} is missing"]
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=rel_str)
    except (OSError, SyntaxError) as exc:
        return [f"target {target!r}: could not parse {rel_str}: {exc}"]
    func = _find_test_function(tree, func_name)
    if func is None:
        return [f"target {target!r}: test function {func_name} not found in {rel_str}"]
    findings: list[str] = []
    if _module_has_skip_pytestmark(tree):
        findings.append(f"target {target!r}: module sets skip/xfail pytestmark")
    if any(_expr_has_skip_marker(dec) for dec in func.decorator_list):
        findings.append(f"target {target!r}: decorated with skip/xfail")
    if _body_calls_skip(func):
        findings.append(f"target {target!r}: calls skip/xfail inside test body")
    if not _body_has_meaningful_assertion(func):
        findings.append(f"target {target!r}: appears to be a no-op or trivial assertion")
    return findings


def _job_block(text: str, job_name: str) -> str | None:
    marker = f"\n  {job_name}:\n"
    start = text.find(marker)
    if start < 0:
        return None
    tail = text[start + len(marker) :]
    match = re.search(r"\n  [A-Za-z0-9_-]+:\n", tail)
    return tail[: match.start()] if match is not None else tail


def _job_steps(job_text: str) -> list[str]:
    steps_idx = job_text.find("\n    steps:\n")
    if steps_idx < 0:
        return []
    body = job_text[steps_idx + len("\n    steps:\n") :]
    parts = re.split(r"(?m)^(?=      - )", body)
    return [part for part in parts if part.startswith("      - ")]


_STEP_IF_RE = re.compile(r"""^      (?:- |  )(?:if|'if'|"if")\s*:""")
_STEP_RUN_RE = re.compile(
    r"""^      (?:- |  )(?:run|'run'|"run")\s*:\s*(?:\.[\\/])?(?:\.stagemesh[\\/]tooling[\\/]venv[\\/](?:bin[\\/]python|Scripts[\\/]python\.exe)|python(?:\.exe)?)\s+scripts[\\/]quality_gate\.py\s+--mode\s+ci(?:\s|$)"""
)


def _step_unconditionally_executes_quality_gate(step_text: str) -> bool:
    lines = step_text.splitlines()
    if any(_STEP_IF_RE.match(line) for line in lines):
        return False
    return any(_STEP_RUN_RE.match(line) for line in lines)


def _job_executes_quality_gate(job_text: str) -> bool:
    return any(_step_unconditionally_executes_quality_gate(step) for step in _job_steps(job_text))


def _check_ci_workflow_preservation(repo_root: Path) -> list[str]:
    workflow = repo_root / ".github" / "workflows" / "ci.yml"
    if not workflow.is_file():
        return ["missing .github/workflows/ci.yml"]
    text = workflow.read_text(encoding="utf-8")
    findings: list[str] = []
    if _job_block(text, "attribution") is None:
        findings.append(".github/workflows/ci.yml missing required job 'attribution'")
    for job_name in ("windows", "linux"):
        block = _job_block(text, job_name)
        if block is None:
            findings.append(f".github/workflows/ci.yml missing required job {job_name!r}")
        elif not _job_executes_quality_gate(block):
            findings.append(
                f".github/workflows/ci.yml job {job_name!r} does not execute scripts/quality_gate.py --mode ci"
            )
    return findings


def _check_active_targets(repo_root: Path, cap: AcceptedCapability) -> list[str]:
    findings: list[str] = []
    for target in (*cap.positive_targets, *cap.negative_targets):
        findings.extend(f"{cap.capability_id}: {msg}" for msg in inspect_pytest_target(repo_root, target))
    return findings


def _test_import_paths(tree: ast.Module) -> set[str]:
    """Find statically imported Python test support modules, including lazy imports."""
    paths: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
            if node.module in {None, "tests"}:
                names.extend(f"tests.{alias.name}" for alias in node.names)
        else:
            continue
        for name in names:
            if name and name != "tests":
                path = name.removeprefix("tests.").replace(".", "/")
                paths.update({f"tests/{path}.py", f"tests/{path}/__init__.py"})
    return paths


def _inert_test_definition(node: ast.stmt, retained: set[str]) -> bool:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    if not node.name.startswith("test_") or node.name in retained or node.decorator_list:
        return False
    if node.args.defaults or any(default is not None for default in node.args.kw_defaults):
        return False
    return (
        node.returns is None
        and not getattr(node, "type_params", ())
        and not any(isinstance(arg, ast.arg) and arg.annotation is not None for arg in ast.walk(node.args))
    )


def _evidence_module(source: str, path: str, targets: set[str]) -> ast.Module:
    tree = ast.parse(source, filename=path)
    retained = targets | {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    retained |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    retained |= {
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("test_")
    }
    tree.body = [node for node in tree.body if not _inert_test_definition(node, retained)]
    return tree


def _pytest_settings(text: str | None) -> object:
    if text is None:
        return None
    config = tomllib.loads(text)
    return config.get("tool", {}).get("pytest", {})


def _check_pytest_settings(root: Path, read_base: Callable[[str], str | None]) -> list[str]:
    path = root / "pyproject.toml"
    try:
        old = _pytest_settings(read_base("pyproject.toml"))
        new = _pytest_settings(path.read_text(encoding="utf-8") if path.is_file() else None)
    except (AttributeError, OSError, ValueError) as exc:
        return [f"pyproject.toml: pytest configuration unavailable: {exc}"]
    if new != old:
        return ["pyproject.toml: trusted-base pytest configuration changed"]
    return []


def _matching_evidence(root: Path, path: str, old: str | None, targets: set[str]) -> ast.Module | None:
    candidate = root / path
    if not candidate.resolve().is_relative_to(root):
        raise ValueError("evidence escapes repository")
    new = candidate.read_text(encoding="utf-8") if candidate.is_file() else None
    if old is None and new is None and not targets:
        return None
    if old is None or new is None:
        raise ValueError("evidence added, missing, or removed")
    old_ast = _evidence_module(old, path, targets)
    if ast.dump(old_ast) != ast.dump(_evidence_module(new, path, targets)):
        raise ValueError("executable test evidence changed")
    return old_ast


def _check_base_evidence(
    root: Path, base: CapabilityRegistry, read_base: Callable[[str], str | None]
) -> list[str]:
    """Compare protected test code and its test-side support, leaving product code free to evolve."""
    targets: dict[str, set[str]] = {}
    for cap in base.capabilities:
        if cap.status == "active":
            for target in (*cap.positive_targets, *cap.negative_targets):
                path, function = target.split("::", 1)
                targets.setdefault(path, set()).add(function)
    pending = set(targets) | {"conftest.py", "tests/conftest.py", "tests/__init__.py"}
    for path in targets:
        for parent in PurePosixPath(path).parents:
            pending.add((parent / "conftest.py").as_posix())
    root = root.resolve()
    visited: set[str] = set()
    findings = _check_pytest_settings(root, read_base)
    while pending:
        path = min(pending)
        pending.remove(path)
        if path in visited:
            continue
        visited.add(path)
        try:
            tree = _matching_evidence(root, path, read_base(path), targets.get(path, set()))
            if tree is not None:
                pending.update(_test_import_paths(tree) - visited)
        except (OSError, SyntaxError, ValueError) as exc:
            findings.append(f"{path}: trusted-base evidence mismatch: {exc}")
    return findings


def _check_base_capability_preserved(
    base_cap: AcceptedCapability,
    cand_map: dict[str, AcceptedCapability],
    candidate_digest: str,
    approved_disposition_digest: str | None,
) -> list[str]:
    cand_cap = cand_map.get(base_cap.capability_id)
    if cand_cap is None:
        return [f"{base_cap.capability_id}: previously accepted capability was removed"]
    approved = approved_disposition_digest is not None and approved_disposition_digest == candidate_digest
    if cand_cap.status == "active":
        findings: list[str] = []
        if any(getattr(base_cap, field) != getattr(cand_cap, field)
               for field in ("area", "introduced_by", "observable_behavior")) and not approved:
            findings.append(f"{base_cap.capability_id}: changing accepted behavior or provenance requires trusted approval")
        missing_platforms = sorted(set(base_cap.platforms) - set(cand_cap.platforms))
        if missing_platforms:
            findings.append(f"{base_cap.capability_id}: dropped required platform(s): {missing_platforms}")
        dropped_pos = sorted(set(base_cap.positive_targets) - set(cand_cap.positive_targets))
        dropped_neg = sorted(set(base_cap.negative_targets) - set(cand_cap.negative_targets))
        if (dropped_pos or dropped_neg) and not approved:
            findings.append(
                f"{base_cap.capability_id}: removing or replacing base targets "
                f"{dropped_pos + dropped_neg} requires trusted accountable disposition approval"
            )
        return findings
    if not approved:
        return [
            f"{base_cap.capability_id}: changing status from 'active' to {cand_cap.status!r} "
            "requires trusted accountable disposition approval matching the candidate registry digest"
        ]
    if cand_cap.status == "replaced" and cand_cap.disposition is not None:
        rep = cand_map.get(cand_cap.disposition.replacement_id or "")
        if rep is None or rep.status != "active":
            return [f"{base_cap.capability_id}: replacement capability must be active"]
        missing_platforms = sorted(set(base_cap.platforms) - set(rep.platforms))
        if missing_platforms:
            return [f"{base_cap.capability_id}: replacement {rep.capability_id} drops platforms {missing_platforms}"]
    return []


def verify_capability_preservation(
    repo_root: Path,
    *,
    base_registry: CapabilityRegistry | None,
    candidate_registry: CapabilityRegistry,
    approved_disposition_digest: str | None = None,
    read_base_test: Callable[[str], str | None] | None = None,
) -> dict[str, object]:
    """Verify candidate preserves all trusted-base accepted capabilities and executable evidence."""
    findings: list[str] = []
    cand_map = candidate_registry.by_id()
    active_caps = [cap for cap in candidate_registry.capabilities if cap.status == "active"]
    for cap in active_caps:
        findings.extend(_check_active_targets(repo_root, cap))
    if base_registry is not None:
        for base_cap in base_registry.capabilities:
            if base_cap.status == "active":
                findings.extend(
                    _check_base_capability_preserved(
                        base_cap, cand_map, candidate_registry.digest, approved_disposition_digest
                    )
                )
    if base_registry is not None and read_base_test is not None:
        findings.extend(_check_base_evidence(repo_root, base_registry, read_base_test))
    findings.extend(_check_ci_workflow_preservation(repo_root))
    if findings:
        raise CapabilityPreservationError(
            "accepted-capability preservation failed:\n" + "\n".join(f"- {item}" for item in findings)
        )
    return {
        "registry_id": candidate_registry.registry_id,
        "candidate_digest": candidate_registry.digest,
        "base_digest": None if base_registry is None else base_registry.digest,
        "base_test_evidence_verified": base_registry is not None and read_base_test is not None,
        "active_capabilities": len(active_caps),
        "verified_targets": sum(len(c.positive_targets) + len(c.negative_targets) for c in active_caps),
    }
