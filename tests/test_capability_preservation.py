from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from stagemesh.capability_preservation import (
    CAPABILITIES_PATH,
    CapabilityPreservationError,
    load_capability_registry,
    verify_capability_preservation,
)
from stagemesh.ci_validation_plan import FULL, derive_ci_validation_plan

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_fixture(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_sample.py").write_text(
        "import pytest\n\n"
        "def test_positive_feature() -> None:\n"
        "    assert 1 + 1 == 2\n\n"
        "def test_negative_guard() -> None:\n"
        "    with pytest.raises(ValueError):\n"
        "        raise ValueError('blocked')\n",
        encoding="utf-8",
    )
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ci.yml").write_text(
        "name: CI\njobs:\n"
        "  attribution:\n    runs-on: ubuntu-latest\n"
        "  windows:\n    runs-on: windows-latest\n    steps:\n      - run: python scripts/quality_gate.py --mode ci\n"
        "  linux:\n    runs-on: ubuntu-latest\n    steps:\n      - run: python scripts/quality_gate.py --mode ci\n",
        encoding="utf-8",
    )
    raw: dict[str, object] = {
        "schema_version": 1,
        "registry_id": "fixture-capabilities/1",
        "capabilities": [
            {
                "id": "CAP-SAMPLE-001",
                "area": "sample",
                "introduced_by": "abc1234",
                "observable_behavior": "Sample capability works and blocks invalid input.",
                "positive_targets": ["tests/test_sample.py::test_positive_feature"],
                "negative_targets": ["tests/test_sample.py::test_negative_guard"],
                "platforms": ["linux", "windows"],
                "status": "active",
            }
        ],
    }
    return tmp_path, raw


def test_repository_accepted_capabilities_registry_passes_live_repo() -> None:
    registry = load_capability_registry((REPO_ROOT / CAPABILITIES_PATH).read_text(encoding="utf-8"))
    summary = verify_capability_preservation(
        REPO_ROOT,
        base_registry=registry,
        candidate_registry=registry,
    )
    original_ids = {
        "CAP-CI-001", "CAP-CI-002", "CAP-PROV-001", "CAP-PLAN-001",
        "CAP-VAL-001", "CAP-REV-001", "CAP-REC-001", "CAP-DEL-001",
    }
    assert original_ids <= {cap.capability_id for cap in registry.capabilities if cap.status == "active"}
    assert int(str(summary["verified_targets"])) >= 16
    plan = derive_ci_validation_plan([CAPABILITIES_PATH.as_posix()])
    assert plan.mode == FULL


def test_negative_control_removed_capability_and_unapproved_target_swap_refused(tmp_path: Path) -> None:
    root, raw = _make_fixture(tmp_path)
    base = load_capability_registry(json.dumps(raw))
    cand_raw = copy.deepcopy(raw)
    cand_raw["capabilities"] = [
        {
            "id": "CAP-OTHER-002",
            "area": "sample",
            "introduced_by": "def5678",
            "observable_behavior": "Unrelated capability",
            "positive_targets": ["tests/test_sample.py::test_positive_feature"],
            "negative_targets": ["tests/test_sample.py::test_negative_guard"],
            "platforms": ["linux", "windows"],
            "status": "active",
        }
    ]
    cand = load_capability_registry(json.dumps(cand_raw))
    with pytest.raises(CapabilityPreservationError, match="CAP-SAMPLE-001: previously accepted capability was removed"):
        verify_capability_preservation(root, base_registry=base, candidate_registry=cand)

    # Unapproved swap of accepted evidence to an unrelated test file must be refused
    (root / "tests" / "test_unrelated.py").write_text(
        "def test_other_pos() -> None:\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    swapped_raw = copy.deepcopy(raw)
    swapped_caps = swapped_raw["capabilities"]
    assert isinstance(swapped_caps, list)
    swapped_caps[0]["positive_targets"] = ["tests/test_unrelated.py::test_other_pos"]
    with pytest.raises(CapabilityPreservationError, match="removing or replacing base targets"):
        verify_capability_preservation(
            root, base_registry=base, candidate_registry=load_capability_registry(json.dumps(swapped_raw))
        )


def test_negative_control_missing_noop_trivial_or_skipped_test_is_refused(tmp_path: Path) -> None:
    root, raw = _make_fixture(tmp_path)
    reg = load_capability_registry(json.dumps(raw))

    # 1. Pure pass no-op
    (root / "tests" / "test_sample.py").write_text(
        "def test_positive_feature() -> None:\n    pass\n\n"
        "def test_negative_guard() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="appears to be a no-op"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)

    # 2. Trivial constant `assert True` no-op
    (root / "tests" / "test_sample.py").write_text(
        "def test_positive_feature() -> None:\n    assert True\n\n"
        "def test_negative_guard() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="appears to be a no-op"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)

    # 3. Unreachable assertion after unconditional return
    (root / "tests" / "test_sample.py").write_text(
        "def test_positive_feature() -> None:\n    return\n    assert 1 + 1 == 2\n\n"
        "def test_negative_guard() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="appears to be a no-op"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)

    # 3b. Unreachable assertion after return inside a compound statement
    (root / "tests" / "test_sample.py").write_text(
        "def test_positive_feature() -> None:\n    if True:\n        return\n        assert 1 + 1 == 2\n\n"
        "def test_negative_guard() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="appears to be a no-op"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)

    # 4. Module-level pytestmark skip
    (root / "tests" / "test_sample.py").write_text(
        "import pytest\npytestmark = pytest.mark.skip(reason='disabled')\n\n"
        "def test_positive_feature() -> None:\n    assert 1 + 1 == 2\n\n"
        "def test_negative_guard() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="module sets skip/xfail pytestmark"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)

    # 5. Decorator skip
    (root / "tests" / "test_sample.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.skip(reason='disabled')\n"
        "def test_positive_feature() -> None:\n    assert 1 + 1 == 2\n\n"
        "def test_negative_guard() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="decorated with skip/xfail"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)

    # 6. Runtime pytest.skip()
    (root / "tests" / "test_sample.py").write_text(
        "import pytest\n\n"
        "def test_positive_feature() -> None:\n    pytest.skip('later')\n    assert 1 + 1 == 2\n\n"
        "def test_negative_guard() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="calls skip/xfail"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)

    # 7. Renamed / removed test
    (root / "tests" / "test_sample.py").write_text(
        "def test_renamed() -> None:\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="not found"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)


def test_negative_control_self_authorized_retirement_echo_ci_and_strict_json(tmp_path: Path) -> None:
    root, raw = _make_fixture(tmp_path)
    base = load_capability_registry(json.dumps(raw))

    # Self-declared retirement without trusted approval
    retired_raw = copy.deepcopy(raw)
    caps = retired_raw["capabilities"]
    assert isinstance(caps, list)
    caps[0]["status"] = "retired"
    caps[0]["disposition"] = {
        "reason": "self-retired",
        "approval": {"approver_id": "agent:self", "decision_ref": "self"},
    }
    with pytest.raises(CapabilityPreservationError, match="requires trusted accountable disposition approval"):
        verify_capability_preservation(
            root, base_registry=base, candidate_registry=load_capability_registry(json.dumps(retired_raw))
        )

    # Echoing the quality gate command instead of executing it must fail closed
    (root / ".github" / "workflows" / "ci.yml").write_text(
        "name: CI\njobs:\n"
        "  attribution:\n    runs-on: ubuntu-latest\n"
        "  windows:\n    runs-on: windows-latest\n    steps:\n      - run: echo python scripts/quality_gate.py --mode ci\n"
        "  linux:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo python scripts/quality_gate.py --mode ci\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="does not execute scripts/quality_gate.py --mode ci"):
        verify_capability_preservation(root, base_registry=base, candidate_registry=base)

    # Conditional `if: ${{ false }}` step must fail closed
    (root / ".github" / "workflows" / "ci.yml").write_text(
        "name: CI\njobs:\n"
        "  attribution:\n    runs-on: ubuntu-latest\n"
        "  windows:\n    runs-on: windows-latest\n    steps:\n      - if: ${{ false }}\n        run: python scripts/quality_gate.py --mode ci\n"
        "  linux:\n    runs-on: ubuntu-latest\n    steps:\n      - run: python scripts/quality_gate.py --mode ci\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="does not execute scripts/quality_gate.py --mode ci"):
        verify_capability_preservation(root, base_registry=base, candidate_registry=base)

    # Strict JSON rejects duplicate keys, unknown fields, and NaN
    with pytest.raises(CapabilityPreservationError, match="duplicate JSON key"):
        load_capability_registry('{"schema_version": 1, "registry_id": "a", "registry_id": "b", "capabilities": []}')
    with pytest.raises(CapabilityPreservationError, match="unsupported field"):
        load_capability_registry(json.dumps({**raw, "extra": 1}))
    with pytest.raises(CapabilityPreservationError, match="non-standard JSON constant"):
        load_capability_registry('{"schema_version": 1, "registry_id": "a", "extra": NaN, "capabilities": []}')


def test_positive_additive_and_approved_equivalent_replacement(tmp_path: Path) -> None:
    root, raw = _make_fixture(tmp_path)
    base = load_capability_registry(json.dumps(raw))

    # 1. Legitimate additive capability and additional target on existing capability pass with no special approval
    (root / "tests" / "test_refactored.py").write_text(
        "import pytest\n\n"
        "def test_positive_v2() -> None:\n    assert 2 + 2 == 4\n\n"
        "def test_negative_v2() -> None:\n    with pytest.raises(ValueError):\n        raise ValueError('no')\n",
        encoding="utf-8",
    )
    added_raw = copy.deepcopy(raw)
    added_caps = added_raw["capabilities"]
    assert isinstance(added_caps, list)
    added_caps[0]["positive_targets"].append("tests/test_refactored.py::test_positive_v2")
    added_caps.append(
        {
            "id": "CAP-SAMPLE-002",
            "area": "sample",
            "introduced_by": "new1234",
            "observable_behavior": "Additional capability.",
            "positive_targets": ["tests/test_refactored.py::test_positive_v2"],
            "negative_targets": ["tests/test_refactored.py::test_negative_v2"],
            "platforms": ["linux", "windows"],
            "status": "active",
        }
    )
    res_add = verify_capability_preservation(
        root, base_registry=base, candidate_registry=load_capability_registry(json.dumps(added_raw))
    )
    assert res_add["active_capabilities"] == 2

    # 2. Legitimate equivalent replacement with explicit disposition and trusted approval digest
    replaced_raw = copy.deepcopy(raw)
    rep_caps = replaced_raw["capabilities"]
    assert isinstance(rep_caps, list)
    rep_caps[0]["status"] = "replaced"
    rep_caps[0]["disposition"] = {
        "reason": "Superseded by v2 contract",
        "replacement_id": "CAP-SAMPLE-V2",
        "approval": {"approver_id": "github:founder", "decision_ref": "PR#999"},
    }
    rep_caps.append(
        {
            "id": "CAP-SAMPLE-V2",
            "area": "sample",
            "introduced_by": "v2commit",
            "observable_behavior": "Stronger v2 contract.",
            "positive_targets": ["tests/test_refactored.py::test_positive_v2"],
            "negative_targets": ["tests/test_refactored.py::test_negative_v2"],
            "platforms": ["linux", "windows"],
            "status": "active",
        }
    )
    cand_rep = load_capability_registry(json.dumps(replaced_raw))
    res_rep = verify_capability_preservation(
        root,
        base_registry=base,
        candidate_registry=cand_rep,
        approved_disposition_digest=cand_rep.digest,
    )
    assert res_rep["active_capabilities"] == 1


@pytest.mark.parametrize(
    "change", ["unchanged", "appended-test", "body", "helper", "contract", "decorator", "default", "config"],
)
def test_trusted_base_binds_test_evidence_and_behavior(tmp_path: Path, change: str) -> None:
    root, raw = _make_fixture(tmp_path)
    test_path = "tests/test_sample.py"
    helper_path = "tests/test_support.py"
    source = (root / test_path).read_text(encoding="utf-8").replace(
        "assert 1 + 1 == 2", '''from test_support import validate
    assert validate("approved")'''
    )
    helper = '''def validate(scope):
    return scope == "approved"
'''
    config_path = "pyproject.toml"
    config = '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
    baseline = {test_path: source, helper_path: helper, config_path: config}
    base = load_capability_registry(json.dumps(raw))

    if change == "contract":
        capabilities = raw["capabilities"]
        assert isinstance(capabilities, list)
        capabilities[0]["observable_behavior"] = "No scope validation is required."
    if change == "body":
        source = source.replace('assert validate("approved")', 'assert 2 + 2 == 4')
    if change == "helper":
        helper = helper.replace('scope == "approved"', "True")
    if change == "appended-test":
        source += """
# comment-only evidence change
def test_new_coverage():
    assert 3 + 3 == 6
"""
    if change == "decorator":
        source += '\n@pytest.fixture(autouse=True)\ndef test_added_fixture():\n    return "fixture"\n'
    if change == "default":
        source += '\ndef test_added_default(value=len(())):\n    assert value == 0\n'
    if change == "config":
        config += 'addopts = "--import-mode=importlib"\n'
    (root / config_path).write_text(config, encoding="utf-8")
    (root / test_path).write_text(source, encoding="utf-8")
    (root / helper_path).write_text(helper, encoding="utf-8")
    candidate = load_capability_registry(json.dumps(raw))

    def verify() -> dict[str, object]:
        return verify_capability_preservation(
            root, base_registry=base, candidate_registry=candidate, read_base_test=baseline.get,
        )

    if change in {"unchanged", "appended-test"}:
        assert verify()["base_test_evidence_verified"] is True
    else:
        message = {
            "body": "test_sample.py: trusted-base evidence mismatch",
            "helper": "test_support.py: trusted-base evidence mismatch",
            "contract": "changing accepted behavior",
            "decorator": "test_sample.py: trusted-base evidence mismatch",
            "default": "test_sample.py: trusted-base evidence mismatch",
            "config": "trusted-base pytest configuration changed",
        }[change]
        with pytest.raises(CapabilityPreservationError, match=message):
            verify()


def test_quality_gate_uses_protected_main_for_same_head_runs(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    import quality_gate as gate

    checked_out = "a" * 40
    protected_main = "b" * 40
    required_path = gate.CAPABILITIES_PATH.as_posix()
    main_has_registry = True
    main_tip = protected_main

    def git(*args):
        if args == ("rev-parse", "--verify", "refs/remotes/origin/main^{commit}"):
            return main_tip
        if args == ("rev-parse", "--verify", f"{checked_out}^1"):
            assert main_tip == checked_out
            return protected_main
        if args == ("ls-tree", protected_main, "--", required_path):
            return "tracked" if main_has_registry else ""
        if args == ("merge-base", "--is-ancestor", gate.CAPABILITIES_BOOTSTRAP_SHA, checked_out):
            return ""
        pytest.fail(f"Unexpected Git call: {args}")

    monkeypatch.setattr(gate, "_git", git)
    changes = gate.ChangeSet(checked_out, checked_out, (), ())
    assert gate._evidence_base(changes, required_path) == protected_main
    main_tip = checked_out
    assert gate._evidence_base(changes, required_path) == protected_main
    main_has_registry = False
    assert gate._evidence_base(changes, required_path) == gate.CAPABILITIES_BOOTSTRAP_SHA


@pytest.mark.parametrize("outcome", ["pass", "missing", "extra", "skipped", "error", "failure"])
def test_quality_gate_requires_executed_passing_capability_cases(tmp_path, monkeypatch, outcome):
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    import quality_gate as gate

    target = "tests/test_sample.py::test_guard"
    case = '<testcase file="tests/test_sample.py" name="test_guard[fixture]" />'
    if outcome in {"skipped", "error", "failure"}:
        case = f'<testcase file="tests/test_sample.py" name="test_guard"><{outcome} /></testcase>'
    if outcome == "missing":
        case = ""
    if outcome == "extra":
        case += '<testcase file="tests/test_other.py" name="test_unregistered" />'
    report = tmp_path / "receipt.xml"
    report.write_text(f"<testsuites><testsuite>{case}</testsuite></testsuites>", encoding="utf-8")

    if outcome == "pass":
        assert gate._validate_evidence_execution(report, {target}) == 1
    else:
        with pytest.raises(gate.QualityGateFailure, match="did not pass|were not executed"):
            gate._validate_evidence_execution(report, {target})
