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
    assert summary["active_capabilities"] == 8
    assert int(str(summary["verified_targets"])) >= 16
    plan = derive_ci_validation_plan([CAPABILITIES_PATH.as_posix()])
    assert plan.mode == FULL


def test_negative_control_removed_capability_is_refused(tmp_path: Path) -> None:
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


def test_negative_control_missing_noop_or_skipped_test_is_refused(tmp_path: Path) -> None:
    root, raw = _make_fixture(tmp_path)
    reg = load_capability_registry(json.dumps(raw))

    # No-op test
    (root / "tests" / "test_sample.py").write_text(
        "def test_positive_feature() -> None:\n    pass\n\n"
        "def test_negative_guard() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="appears to be a no-op"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)

    # Skipped test via decorator
    (root / "tests" / "test_sample.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.skip(reason='disabled')\n"
        "def test_positive_feature() -> None:\n    assert True\n\n"
        "def test_negative_guard() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="decorated with skip/xfail"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)

    # Skipped test via runtime pytest.skip()
    (root / "tests" / "test_sample.py").write_text(
        "import pytest\n\n"
        "def test_positive_feature() -> None:\n    pytest.skip('later')\n    assert True\n\n"
        "def test_negative_guard() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="calls skip/xfail"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)

    # Renamed / removed test
    (root / "tests" / "test_sample.py").write_text(
        "def test_renamed() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    with pytest.raises(CapabilityPreservationError, match="not found"):
        verify_capability_preservation(root, base_registry=reg, candidate_registry=reg)


def test_negative_control_self_authorized_retirement_and_weakened_ci_are_refused(tmp_path: Path) -> None:
    root, raw = _make_fixture(tmp_path)
    base = load_capability_registry(json.dumps(raw))

    # Candidate tries to self-retire CAP-SAMPLE-001 without trusted disposition approval
    retired_raw = copy.deepcopy(raw)
    caps = retired_raw["capabilities"]
    assert isinstance(caps, list)
    caps[0]["status"] = "retired"
    caps[0]["disposition"] = {
        "reason": "self-retired",
        "approval": {"approver_id": "agent:self", "decision_ref": "self"},
    }
    cand_retired = load_capability_registry(json.dumps(retired_raw))
    with pytest.raises(CapabilityPreservationError, match="requires trusted accountable disposition approval"):
        verify_capability_preservation(root, base_registry=base, candidate_registry=cand_retired)

    # Candidate drops required platform
    dropped_plat = copy.deepcopy(raw)
    dropped_caps = dropped_plat["capabilities"]
    assert isinstance(dropped_caps, list)
    dropped_caps[0]["platforms"] = ["linux"]
    with pytest.raises(CapabilityPreservationError, match="dropped required platform"):
        verify_capability_preservation(
            root, base_registry=base, candidate_registry=load_capability_registry(json.dumps(dropped_plat))
        )

    # Candidate weakens CI workflow
    (root / ".github" / "workflows" / "ci.yml").write_text("name: CI\njobs:\n  linux:\n    runs-on: ubuntu-latest\n", encoding="utf-8")
    with pytest.raises(CapabilityPreservationError, match="missing required CI gate marker"):
        verify_capability_preservation(root, base_registry=base, candidate_registry=base)


def test_positive_additive_refactor_and_approved_equivalent_replacement(tmp_path: Path) -> None:
    root, raw = _make_fixture(tmp_path)
    base = load_capability_registry(json.dumps(raw))

    # 1. Legitimate additive capability passes with no special approval
    added_raw = copy.deepcopy(raw)
    added_caps = added_raw["capabilities"]
    assert isinstance(added_caps, list)
    added_caps.append(
        {
            "id": "CAP-SAMPLE-002",
            "area": "sample",
            "introduced_by": "new1234",
            "observable_behavior": "Additional capability.",
            "positive_targets": ["tests/test_sample.py::test_positive_feature"],
            "negative_targets": ["tests/test_sample.py::test_negative_guard"],
            "platforms": ["linux", "windows"],
            "status": "active",
        }
    )
    res_add = verify_capability_preservation(
        root, base_registry=base, candidate_registry=load_capability_registry(json.dumps(added_raw))
    )
    assert res_add["active_capabilities"] == 2

    # 2. Legitimate test-file refactor preserving equivalent-or-stronger positive & negative targets
    (root / "tests" / "test_refactored.py").write_text(
        "import pytest\n\n"
        "def test_positive_v2() -> None:\n    assert 2 + 2 == 4\n\n"
        "def test_negative_v2() -> None:\n    with pytest.raises(ValueError):\n        raise ValueError('no')\n",
        encoding="utf-8",
    )
    refactored_raw = copy.deepcopy(raw)
    ref_caps = refactored_raw["capabilities"]
    assert isinstance(ref_caps, list)
    ref_caps[0]["positive_targets"] = ["tests/test_refactored.py::test_positive_v2"]
    ref_caps[0]["negative_targets"] = ["tests/test_refactored.py::test_negative_v2"]
    res_ref = verify_capability_preservation(
        root, base_registry=base, candidate_registry=load_capability_registry(json.dumps(refactored_raw))
    )
    assert res_ref["active_capabilities"] == 1

    # 3. Legitimate equivalent replacement with explicit disposition and trusted approval digest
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
