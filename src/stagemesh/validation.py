from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from .audit import record_audit
from .auto_plan import GENERATED_BY, AutoPlanError, profile_payload
from .contract_binding import contract_for_candidate
from .contracts import (
    BoundChangeContract,
    ChangeContract,
    ContractError,
    GateCommand,
    candidate_workspace,
    canonical_contract_json,
    changed_files,
    declarative_invariants,
    evaluate_contract,
    parse_contract,
    scope_classification,
    scope_policy_hash,
    scope_policy_payload,
    task_contract_path,
)
from .candidate_inspection import (
    inspect_candidate_diff,
    quarantine_candidate,
    record_candidate_inspection,
)
from .domain import EvidenceKind, EvidenceStatus, ExecutionKind, ExecutionStatus
from .e2e_evidence import (
    E2EEvidenceManifest,
    E2EEvidenceValidationError,
    validate_e2e_evidence_manifest,
)
from .focused_validation import audited_component_gates, discover_focused_gates, with_focused_gates
from .git import GitError
from .persistence import Store
from .process_identity import owner_execution_fields
from .queue_control import OperatorStopRequested
from .remediation import finding_identity
from .review_identity import IMPLEMENTATION_DERIVATION, implementation_identity
from .validation_plan import (
    DOCS_ONLY,
    contract_with_browser_e2e_gates,
    derive_validation_plan,
    with_required_checks,
)
from .workspaces import task_workspace
from .validation_reuse import (
    GATE_REUSE_POLICY_VERSION,
    GateReuse,
    candidate_tree,
    load_prior_passes,
    select_files,
)
from .validation_services import (
    ValidationServiceError,
    discover_validation_services,
    run_configured_evaluations,
)


def _gate_signature(gate: GateCommand) -> tuple[tuple[str, ...], str | None, tuple[tuple[str, str], ...]]:
    return tuple(gate.command), gate.cwd, tuple(tuple(item) for item in gate.env)


def current_profile_gates(
    store: Store, project: Path, task_id: str, bound: BoundChangeContract
) -> tuple[GateCommand, ...]:
    """Current project-policy gates for a still-bound generated contract."""
    path = task_contract_path(project, task_id)
    if path is None:
        return ()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("generated_by") != GENERATED_BY:
            return ()
        if canonical_contract_json(parse_contract(raw)) != bound.canonical_json:
            return ()
        planned = profile_payload(store, project, task_id)
        if planned is None:
            return ()
        current = parse_contract(planned[0])
    except (OSError, ValueError, TypeError, AutoPlanError, ContractError):
        return ()
    return current.gates


def contract_with_current_profile_gates(
    store: Store, project: Path, task_id: str, bound: BoundChangeContract
) -> tuple[ChangeContract, dict[str, Any] | None]:
    """Add current profile gates without changing the frozen contract's scope authority."""
    contract = bound.contract
    existing = {_gate_signature(gate) for gate in contract.gates}
    names = {gate.name for gate in contract.gates}
    additions: list[GateCommand] = []
    for gate in current_profile_gates(store, project, task_id, bound):
        if _gate_signature(gate) in existing:
            continue
        name = gate.name
        if name in names:
            name = f"current-profile:{name}"
        names.add(name)
        additions.append(replace(gate, name=name))
    if not additions:
        return contract, None
    signatures = [
        {"name": gate.name, "command": list(gate.command), "cwd": gate.cwd, "env": list(gate.env)}
        for gate in additions
    ]
    digest = hashlib.sha256(json.dumps(signatures, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return replace(contract, required_tests=contract.required_tests + tuple(additions)), {
        "mode": "additive",
        "digest": digest,
        "gates": signatures,
        "note": "current profile gates strengthen validation; the frozen contract still controls scope",
    }


def current_validation_outcome(
    store: Store, project: Path, task_id: str, candidate_sha: str, bound: BoundChangeContract
) -> tuple[EvidenceStatus | None, bool]:
    """Latest exact validation outcome and whether its failure was held for ordinary remediation."""
    _contract, policy = contract_with_current_profile_gates(store, project, task_id, bound)
    rows = store.conn.execute(
        "SELECT status, payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind=? "
        "ORDER BY created_at DESC, rowid DESC",
        (task_id, candidate_sha, EvidenceKind.VALIDATION),
    ).fetchall()
    for index, row in enumerate(rows):
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("contract_hash") != bound.digest:
            continue
        if policy is not None:
            recorded = payload.get("current_profile_validation")
            if not isinstance(recorded, dict) or recorded.get("digest") != policy["digest"]:
                continue
        try:
            status = EvidenceStatus(str(row["status"]))
        except ValueError:
            continue
        retained = (
            index == 0 and status is EvidenceStatus.FAILED and payload.get("retained_deterministic_failure") is True
            and (policy is not None or payload.get("current_profile_validation") is None)
            and all(payload.get(key) == value for key, value in bound.evidence_payload().items())
        )
        return status, retained
    return None, False


def current_validation_status(
    store: Store, project: Path, task_id: str, candidate_sha: str, bound: BoundChangeContract,
) -> EvidenceStatus | None:
    return current_validation_outcome(store, project, task_id, candidate_sha, bound)[0]


def record_e2e_evidence_in_validation(
    payload: dict[str, Any],
    manifest: E2EEvidenceManifest,
    bound: Any,
    *,
    project: Path,
    artifact_root: Path | None = None,
) -> dict[str, Any]:
    """Bind and validate an E2E evidence manifest into the validation evidence payload."""
    validate_e2e_evidence_manifest(
        manifest,
        bound,
        expected_candidate_sha=payload.get("candidate_sha") or bound.candidate_sha,
        expected_service_fingerprint=discover_validation_services(project).fingerprint,
        artifact_root=artifact_root,
    )
    payload["e2e_evidence"] = manifest.to_dict()
    return payload



def _integration_ref(project: Path) -> str | None:
    try:
        from .baseline import resolve_integration_ref
        from .config import load_config

        return resolve_integration_ref(project, load_config(project).integration_ref)
    except Exception:  # noqa: BLE001 - selection hygiene must never fail validation; without a ref nothing is excluded
        return None


def _inspection_workspace(store: Store, project: Path, task_id: str, candidate_sha: str) -> Path | None:
    """Return the agent worktree unless a trusted mechanical derivation produced this SHA."""
    derived = store.conn.execute(
        "SELECT 1 FROM audit_events WHERE event_type=? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.task_id')=? "
        "AND json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, '$.candidate_sha')=? LIMIT 1",
        (IMPLEMENTATION_DERIVATION, task_id, candidate_sha),
    ).fetchone()
    identity = implementation_identity(store, task_id, candidate_sha)
    origins = identity.get("origins", []) if identity is not None else []
    if derived is not None and origins and all(origin.get("candidate_sha") != candidate_sha for origin in origins):
        return None
    return task_workspace(project, task_id)


class Validator:
    def validate(
        self, store: Store, task_id: str, candidate_sha: str, project: Path,
        *, e2e_evidence: E2EEvidenceManifest | None = None,
        artifact_root: Path | None = None,
        prerequisite_manifest: dict[str, Any] | None = None,
        retain_failure: bool = False,
    ) -> EvidenceStatus:
        execution_id = store.start_execution(
            task_id=task_id,
            claim_id=None,
            kind=ExecutionKind.VALIDATION,
            candidate_sha=candidate_sha,
            actor="stagemesh-validator",
            **owner_execution_fields(),
        )
        bound = None
        try:
            bound = contract_for_candidate(store, task_id, candidate_sha, project)
            contract = bound.contract
            contract, current_profile_validation = contract_with_current_profile_gates(store, project, task_id, bound)
            from .config import load_config

            project_config = load_config(project)
            spec_config = project_config.spec_governance
            try:
                inspected_files = tuple(changed_files(project, candidate_sha, bound.baseline_sha))
            except (GitError, OSError):
                inspected_files = ()
            # The bound baseline measures the change and the scope check sees all of it. Automatic selection (browser end-to-end,
            # nearby tests, risk class) uses only the candidate's own files when the baseline is demonstrably behind the integration ref.
            selection = select_files(
                project, candidate_sha, bound.baseline_sha, inspected_files, _integration_ref(project), contract.gates,
            )
            selected_files = selection.selection_files
            declared_names = {gate.name for gate in contract.gates}
            contract = contract_with_browser_e2e_gates(project, contract, selected_files)
            conventional_gates = discover_focused_gates(project, selected_files, contract, candidate_sha=candidate_sha)
            contract = with_focused_gates(contract, conventional_gates)
            impact_plan = derive_validation_plan(contract, selected_files)
            component_gates = audited_component_gates(contract, impact_plan)
            contract = with_focused_gates(contract, component_gates)
            focused_gates = conventional_gates + component_gates
            exploratory = tuple(gate.name for gate in contract.gates if gate.name not in declared_names)
            plan = with_required_checks(contract, derive_validation_plan(contract, selected_files))
            gate_reuse = GateReuse(candidate_tree(project, candidate_sha), bound.digest, load_prior_passes(store, task_id))
            services = discover_validation_services(project)
            service_fingerprint = services.fingerprint
            evaluation = evaluate_contract(
                project,
                candidate_sha,
                replace(contract, validation_classification=plan.classification, validation_risk=plan.risk_level,
                        validation_escalation_reasons=plan.escalation_reasons),
                baseline_sha=bound.baseline_sha,
                run_gates=True,
                gate_reuse=gate_reuse,
            )
            findings = list(evaluation.findings)
            from .workload_preflight import WorkloadPreflightError, candidate_workflow_findings

            try:
                findings.extend(candidate_workflow_findings(
                    project, store, task_id, bound.baseline_sha, candidate_sha,
                ))
            except (WorkloadPreflightError, GitError, OSError) as exc:
                raise ContractError(f"candidate workflow authority cannot be verified: {exc}") from exc
            diff_inspection: dict[str, Any] | None = None
            try:
                if bound.baseline_sha is None:
                    raise ValueError("candidate has no pinned baseline SHA")
                diff_inspection = inspect_candidate_diff(
                    project,
                    bound.baseline_sha,
                    candidate_sha,
                    contract,
                    workspace=_inspection_workspace(store, project, task_id, candidate_sha),
                )
                record_candidate_inspection(store, task_id, diff_inspection)
                if diff_inspection["disposition"] == "QUARANTINED":
                    diff_inspection["quarantine_ref"] = quarantine_candidate(
                        store, project, task_id, diff_inspection
                    )
                    findings.append(
                        {
                            "severity": "error",
                            "code": "candidate_diff_quarantined",
                            "path": ".",
                            "message": "independent diff inspection quarantined the exact candidate commit",
                        }
                    )
                elif diff_inspection["disposition"] == "REVIEW_REQUIRED":
                    findings.append(
                        {
                            "severity": "review",
                            "code": "candidate_diff_independent_review_required",
                            "path": ".",
                            "message": "candidate risk signals require independent review before promotion",
                        }
                    )
            except (GitError, OSError, ValueError) as exc:
                findings.append(
                    {
                        "severity": "error",
                        "code": "candidate_diff_inspection_failed",
                        "path": ".",
                        "message": f"independent candidate diff inspection failed: {exc}",
                    }
                )
            executed = tuple(gate.name for gate in evaluation.gates)
            missing: tuple[str, ...] = ()
            if contract.explicit:
                # Plan labels are not evidence: every planned check must have actually executed.
                missing = tuple(dict.fromkeys(name for name in plan.planned_checks if name not in executed))
                findings.extend(
                    {
                        "severity": "error",
                        "code": "planned_check_missing_command",
                        "message": f"planned check '{name}' has no executable gate and did not run",
                    }
                    for name in missing
                )
                if contract.acceptance_criteria and not executed:
                    findings.append(
                        {
                            "severity": "error",
                            "code": "acceptance_criteria_without_executable_gate",
                            "message": "acceptance criteria require at least one executed validation gate",
                        }
                    )

            manifest_load_error = False
            if prerequisite_manifest is None:
                spec_manifest_paths = [
                    project / ".stagemesh" / "contracts" / f"{task_id}.spec_manifest.json",
                    project / ".stagemesh" / "spec-manifest.json",
                ]
                for p in spec_manifest_paths:
                    if p.is_file():
                        try:
                            prerequisite_manifest = json.loads(p.read_text(encoding="utf-8"))
                            break
                        except (OSError, ValueError) as exc:
                            findings.append({
                                "severity": "error",
                                "code": "spec_manifest_load_failure",
                                "message": f"cannot read prerequisite manifest from {p}: {exc}",
                            })
                            manifest_load_error = True
                            break

            is_spec_governed = bool(
                contract.spec_refs
                and any("openspec/" in r or "adapter.json" in r or r.startswith("specs/") for r in contract.spec_refs)
            ) or any("openspec/" in f or f == "adapter.json" for f in inspected_files) or any(
                "openspec/" in f or f == "adapter.json" for f in contract.allowed_files
            )

            if prerequisite_manifest is None and is_spec_governed and not manifest_load_error:
                findings.append({
                    "severity": "error",
                    "code": "spec_manifest_missing",
                    "message": "specification modification requires pinned adapter validation and prerequisite manifest",
                })

            spec_verdict = None
            if prerequisite_manifest is not None:
                from .spec_integrity import (
                    resolve_pinned_adapter,
                    validate_manifest_discovery,
                    validate_prerequisite_manifest,
                )

                discovery_errors: tuple[str, ...] = ()
                if isinstance(prerequisite_manifest, dict):
                    adapter_info = prerequisite_manifest.get("adapter", {})
                else:
                    adapter_info = {}
                if isinstance(adapter_info, dict) and isinstance(prerequisite_manifest, dict):
                    name = adapter_info.get("name")
                    version = adapter_info.get("version")
                    if isinstance(name, str) and isinstance(version, str):
                        try:
                            adapter = resolve_pinned_adapter(
                                name,
                                version,
                                contract_path=adapter_info.get("contract_path")
                                or prerequisite_manifest.get("contract_path")
                                or "adapter.json",
                            )
                            with candidate_workspace(project, bound.baseline_sha) as baseline_project:
                                before_snapshot = adapter.discover(baseline_project)
                            with candidate_workspace(project, candidate_sha) as candidate_project:
                                after_snapshot = adapter.discover(candidate_project)
                            discovery_errors = validate_manifest_discovery(
                                prerequisite_manifest,
                                before_snapshot,
                                after_snapshot,
                                inspected_files,
                                base_revision=bound.baseline_sha,
                                candidate_revision=candidate_sha,
                            )
                        except Exception as exc:
                            findings.append({
                                "severity": "error",
                                "code": "spec_adapter_validation_failed",
                                "message": f"pinned adapter validation failed: {exc}",
                            })

                spec_verdict = validate_prerequisite_manifest(
                    prerequisite_manifest,
                    allowed_files=contract.allowed_files,
                    expected_candidate_revision=candidate_sha,
                    expected_base_revision=bound.baseline_sha,
                    expected_changed_files=inspected_files,
                    risk_policy=spec_config.risk_policy() if spec_config is not None else None,
                    risk_policy_fingerprint=(
                        spec_config.risk_policy_fingerprint if spec_config is not None else None
                    ),
                    executed_gates=executed,
                )
                if isinstance(prerequisite_manifest, dict):
                    declared_behavioral_gates = {
                        str(item.get("gate"))
                        for item in prerequisite_manifest.get("behavioral_evidence", [])
                        if isinstance(item, dict) and isinstance(item.get("gate"), str) and item.get("gate")
                    }
                    missing_behavioral_gates = sorted(declared_behavioral_gates - set(executed))
                    if missing_behavioral_gates:
                        spec_verdict = replace(
                            spec_verdict,
                            ok=False,
                            errors=spec_verdict.errors
                            + tuple(
                                f"behavioral evidence gate '{gate}' did not execute for the exact candidate"
                                for gate in missing_behavioral_gates
                            ),
                        )
                if discovery_errors:
                    spec_verdict = replace(
                        spec_verdict,
                        ok=False,
                        errors=spec_verdict.errors + discovery_errors,
                    )
                if not spec_verdict.ok:
                    for err in spec_verdict.errors:
                        findings.append({"severity": "error", "code": "spec_governance_failure", "message": err})
                if spec_verdict.review_findings:
                    for rf in spec_verdict.review_findings:
                        findings.append({"severity": "warning", "code": "spec_semantic_overlap", "message": rf})

            has_error_findings = any(f.get("severity") == "error" for f in findings)
            status = (
                EvidenceStatus.PASSED
                if evaluation.passed and not has_error_findings
                else EvidenceStatus.FAILED
            )
            payload = {
                "validator": "contract",
                **bound.evidence_payload(),
                "validation_plan": plan.to_dict(),
                "focused_validation": {
                    "discovered": [gate.name for gate in focused_gates],
                    "conventional_discovered": [gate.name for gate in conventional_gates],
                    "audited_component_discovered": [gate.name for gate in component_gates],
                    "required_gates_replaced": False,
                },
                "objective": contract.objective,
                "review_invariants": list(declarative_invariants(contract)),
                "changed_files": list(evaluation.changed_files),
                "scope": scope_classification(contract, evaluation.changed_files),
                "diff_inspection": diff_inspection,
                "findings": findings,
                "validation_checks": {
                    "planned": list(plan.planned_checks),
                    "executed": list(executed),
                    "missing": list(missing),
                },
                "check_roles": {
                    "required": [name for name in executed if name not in exploratory],
                    "exploratory": [name for name in executed if name in exploratory],
                },
                "selection": selection.to_dict(),
                "validation_reuse": {
                    "policy_version": GATE_REUSE_POLICY_VERSION,
                    "ran": [gate.name for gate in evaluation.gates if gate.reused_from is None],
                    "reused": [
                        {"gate": gate.name, "from": gate.reused_from}
                        for gate in evaluation.gates
                        if gate.reused_from is not None
                    ],
                    "note": "a prior PASSED result is reused only for an identical tree, contract, command, environment and policy; "
                    "hosted checks and independent review never reuse local results",
                },
                "gates": [
                    {
                        "name": gate.name,
                        "status": gate.status,
                        "command": list(gate.command),
                        "returncode": gate.returncode,
                        "failure_kind": gate.failure_kind,
                        **gate.provenance(),
                    }
                    for gate in evaluation.gates
                ],
            }
            if current_profile_validation is not None:
                payload["current_profile_validation"] = current_profile_validation
            if contract.scope_mode is not None:
                payload["scope_policy"] = {
                    "task_id": task_id,
                    "baseline_sha": bound.baseline_sha,
                    "candidate_sha": candidate_sha,
                    "policy_hash": scope_policy_hash(contract),
                    **scope_policy_payload(contract),
                }
            if spec_verdict is not None:
                payload["spec_governance"] = spec_verdict.to_dict()

            evaluation_services = services
            if plan.classification == DOCS_ONLY:
                evaluation_services = replace(services, services=tuple(
                    service for service in services.services if service.name not in services.conventional_services
                ))
            if any(s.kind in {"browser", "api"} for s in evaluation_services.services):
                output_root = (artifact_root or project / ".stagemesh" / "artifacts" / "e2e") / execution_id
                candidate = store.latest_candidate(task_id)
                implementation_provider = (
                    str(candidate["produced_by"]) if candidate is not None else None
                )
                try:
                    manifests, e2e_gates, e2e_findings = run_configured_evaluations(
                        project,
                        bound,
                        evaluation_services,
                        output_root,
                        implementation_provider=implementation_provider,
                    )
                    payload["e2e_evaluations"] = manifests
                    payload["e2e_artifact_root"] = str(output_root)
                    payload["gates"].extend(e2e_gates)
                    findings.extend(e2e_findings)
                    if e2e_findings:
                        status = EvidenceStatus.FAILED
                except (ValidationServiceError, GitError, OSError, E2EEvidenceValidationError) as exc:
                    from .remediation import bounded_failure_text

                    status = EvidenceStatus.FAILED
                    findings.append({"severity": "error", "code": "gate_failed",
                                     "message": "configured E2E evaluation unavailable",
                                     "failure_kind": "environment", "stderr": bounded_failure_text(exc)})
            if e2e_evidence is not None:
                try:
                    validate_e2e_evidence_manifest(
                        e2e_evidence, bound, expected_candidate_sha=candidate_sha,
                        expected_service_fingerprint=service_fingerprint, artifact_root=artifact_root,
                    )
                    matching = [gate for gate in evaluation.gates if gate.command == e2e_evidence.command]
                    expected_status = "PASSED" if e2e_evidence.result == "PASS" else "FAILED"
                    if not matching or any(
                        gate.status != expected_status or gate.returncode is None
                        or (gate.returncode == 0) != (e2e_evidence.result == "PASS")
                        for gate in matching
                    ):
                        raise E2EEvidenceValidationError("E2E command/result does not match executed gates")
                    record_e2e_evidence_in_validation(
                        payload, e2e_evidence, bound, project=project, artifact_root=artifact_root,
                    )
                    if e2e_evidence.result == "FAIL":
                        status = EvidenceStatus.FAILED
                except E2EEvidenceValidationError as exc:
                    status = EvidenceStatus.FAILED
                    findings.append({"severity": "error", "code": "invalid_e2e_evidence", "message": str(exc)})
        except OperatorStopRequested as exc:
            if exc.cleanup_complete:
                try:
                    store.finish_execution(
                        execution_id, ExecutionStatus.FAILED,
                        result="stop_monitor_failed" if exc.monitor_failed else "operator_stop",
                    )
                except Exception as completion_error:
                    exc.add_note("validation stop completion could not be persisted")
                    raise exc from completion_error
            else:
                try:
                    store.retain_execution_for_cleanup(execution_id, "validation gate cleanup unconfirmed")
                except Exception as ownership_error:  # preserve control flow when durable storage is unavailable
                    exc.add_note("validation cleanup ownership could not be persisted")
                    raise exc from ownership_error
                try:
                    identity = getattr(exc, "gate_identity", None)
                    record_audit(store, "validation.cleanup_incomplete", {
                        "execution_id": execution_id, "task_id": task_id, "candidate_sha": candidate_sha,
                        **(bound.evidence_payload() if bound else {}),
                        "gate_cwd": getattr(exc, "gate_cwd", None),
                        "gate_identity": None if identity is None else {
                            "pid": identity.pid, "create_time": identity.create_time,
                            "boot_id": identity.boot_id, "executable": identity.executable,
                        },
                        "retained_workspace": exc.retained_workspace,
                        "retained_gate_temp": getattr(exc, "retained_gate_temp", None),
                    })
                except Exception as audit_error:
                    exc.add_note("validation cleanup detail audit could not be persisted")
                    raise exc from audit_error
            raise
        except ValidationServiceError as exc:
            from .remediation import bounded_failure_text

            status = EvidenceStatus.FAILED
            payload = {"validator": "contract", **(bound.evidence_payload() if bound else {}),
                       "findings": [{"code": "gate_failed", "message": "invalid E2E prerequisites",
                                     "failure_kind": "environment", "stderr": bounded_failure_text(exc)}]}
        except ContractError as exc:
            status = EvidenceStatus.FAILED
            payload = {"validator": "contract", **(bound.evidence_payload() if bound else {}),
                       "findings": [{"code": "invalid_contract", "message": str(exc)}]}
        if retain_failure and status is EvidenceStatus.FAILED:
            payload["retained_deterministic_failure"] = True
        store.add_evidence(task_id, candidate_sha, EvidenceKind.VALIDATION, status, payload)
        if status is EvidenceStatus.FAILED:
            for item in payload.get("findings", []):
                message = str(item.get("message", "validation failed"))
                store.upsert_finding(
                    finding_identity(candidate_sha, message, item.get("path")),
                    task_id,
                    candidate_sha,
                    str(item.get("severity", "error")),
                    message,
                )
        elif status is EvidenceStatus.PASSED:
            for item in payload.get("findings", []):
                if item.get("severity") == "warning":
                    message = str(item.get("message", "warning"))
                    store.upsert_finding(
                        finding_identity(candidate_sha, message, item.get("path")),
                        task_id,
                        candidate_sha,
                        "warning",
                        message,
                    )
            # Only a fresh passed validation can supersede old parser errors.
            # Other validation/review findings remain open for actual remediation.
            for previous in store.conn.execute(
                "SELECT id, payload FROM evidence WHERE task_id=? AND candidate_sha=? AND kind='VALIDATION' AND status='FAILED'",
                (task_id, candidate_sha),
            ).fetchall():
                for item in json.loads(previous["payload"]).get("findings", []):
                    if item.get("code") != "invalid_contract":
                        continue
                    identity = finding_identity(candidate_sha, str(item.get("message", "")), item.get("path"))
                    if any(str(f["id"]) == identity for f in store.open_findings_for_candidate(task_id, candidate_sha)):
                        store.close_finding(identity)
                        record_audit(store, "contract.invalid_finding_resolved", {
                            "task_id": task_id, "candidate_sha": candidate_sha, "finding_id": identity,
                            "previous_evidence_id": previous["id"], **bound.evidence_payload(),
                            "reason": "fresh validation passed the explicitly repaired contract",
                        })
        store.finish_execution(
            execution_id,
            ExecutionStatus.SUCCEEDED if status is EvidenceStatus.PASSED else ExecutionStatus.FAILED,
            candidate_sha,
        )
        return status
