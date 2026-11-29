import json
import shlex
import sys
from pathlib import Path

import pytest
from test_run_ready import _project

from stagemesh.cli import _configure_governance_profile, build_parser, main
from stagemesh.config import ConfigValidationError, load_config
from stagemesh.run_window import resolve_merge_defaults

AUTHORITY = {
    "version": 1,
    "authority_id": "project-owner:example",
    "approver_id": "owner:example",
}


def _write(project: Path, **overrides: object) -> None:
    data: dict[str, object] = {
        "governance_profile": "governed-sdd",
        "providers": {"planner": "planner", "challenger": "challenger"},
        "authorization": {"unattended_providers": ["planner", "challenger"]},
        "routing": {"require_independent_review": True},
        "planning_gate": {
            "planner_provider": "planner",
            "challenger_provider": "challenger",
            "approval_authority": AUTHORITY,
        },
        "merging": {"mode": "pr_only"},
    }
    data.update(overrides)
    runtime = project / ".stagemesh"
    runtime.mkdir()
    (runtime / "config.json").write_text(json.dumps(data), encoding="utf-8")


def test_governed_sdd_profile_enables_all_required_planning_gates(tmp_path: Path) -> None:
    _write(tmp_path)

    config = load_config(tmp_path)

    assert config.governance_profile == "governed-sdd"
    assert config.require_approved_spec is True
    assert config.require_plan_challenge is True
    assert config.require_independent_review is True
    assert config.planner_provider == "planner"
    assert config.challenger_provider == "challenger"
    assert config.approval_authority is not None
    assert config.plan_approval == "operator"
    assert config.merging.mode == "pr_only"


@pytest.mark.parametrize("mode", ["operator", "approved-spec", "unexpected"])
def test_governed_config_preserves_explicit_plan_approval_mode(tmp_path: Path, mode: str) -> None:
    gate = {
        "planner_provider": "planner",
        "challenger_provider": "challenger",
        "approval_authority": {**AUTHORITY, "approver_id": "github:owner"},
        "plan_approval": mode,
    }
    _write(tmp_path, github={"owner": "owner", "repo": "fixture"}, planning_gate=gate)
    if mode == "unexpected":
        with pytest.raises(ConfigValidationError, match="plan_approval must be"):
            load_config(tmp_path)
    else:
        assert load_config(tmp_path).plan_approval == mode


def test_governed_approved_spec_mode_requires_a_github_approver(tmp_path: Path) -> None:
    _write(tmp_path, github={"owner": "owner", "repo": "fixture"}, planning_gate={
        "planner_provider": "planner",
        "challenger_provider": "challenger",
        "approval_authority": AUTHORITY,
        "plan_approval": "approved-spec",
    })
    with pytest.raises(ConfigValidationError, match="github:<owner-login>"):
        load_config(tmp_path)


def test_governed_approved_spec_reserves_github_source_identity(tmp_path: Path) -> None:
    _write(tmp_path, github={"owner": "owner", "repo": "fixture"}, planning_gate={
        "planner_provider": "planner",
        "challenger_provider": "challenger",
        "approval_authority": {**AUTHORITY, "approver_id": "github:owner"},
        "plan_approval": "approved-spec",
    }, task_sources=[{"name": "github", "type": "json", "path": "backlog.json"}])
    with pytest.raises(ConfigValidationError, match="reserves the github task source name"):
        load_config(tmp_path)


def test_governed_github_config_with_no_mode_keeps_operator_approval(tmp_path: Path) -> None:
    _write(tmp_path, github={"owner": "owner", "repo": "fixture"}, planning_gate={
        "planner_provider": "planner",
        "challenger_provider": "challenger",
        "approval_authority": {**AUTHORITY, "approver_id": "github:owner"},
    })
    assert load_config(tmp_path).plan_approval == "operator"


def test_governed_approved_spec_merging_requires_hosted_project_opt_in(tmp_path: Path) -> None:
    _write(tmp_path, github={"owner": "owner", "repo": "fixture"}, planning_gate={
        "planner_provider": "planner",
        "challenger_provider": "challenger",
        "approval_authority": {**AUTHORITY, "approver_id": "github:owner"},
        "plan_approval": "approved-spec",
    })
    config_path = tmp_path / ".stagemesh" / "config.json"
    settings = json.loads(config_path.read_text(encoding="utf-8"))
    parser = build_parser()
    default = parser.parse_args(["run-window"])
    assert not resolve_merge_defaults(load_config(tmp_path), default)["auto_merge_ff"]
    with pytest.raises(ValueError, match="project opt-in"):
        resolve_merge_defaults(load_config(tmp_path), parser.parse_args(["run-window", "--auto-merge-ff"]))

    settings["merging"] = {"mode": "hosted", "required_checks": ["quality"]}
    config_path.write_text(json.dumps(settings), encoding="utf-8")
    config = load_config(tmp_path)
    assert config.merging.mode == "hosted"
    assert resolve_merge_defaults(config, default)["auto_merge_ff"]
    assert not resolve_merge_defaults(config, parser.parse_args(["run-window", "--pr-only"]))["auto_merge_ff"]
    with pytest.raises(ValueError, match="requires --ci-mode immediate"):
        resolve_merge_defaults(config, parser.parse_args(["run-window", "--ci-mode", "batch"]))
    with pytest.raises(ValueError, match="merging.mode=hosted"):
        resolve_merge_defaults(config, parser.parse_args(["run-window", "--merge-policy", "stagemesh"]))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"routing": {"require_independent_review": False}}, "independent_review"),
        ({"planning_gate": {"planner_provider": "planner", "challenger_provider": "challenger", "approval_authority": AUTHORITY, "require_approved_spec": False}}, "require_approved_spec"),
        ({"planning_gate": {"planner_provider": "planner", "challenger_provider": "challenger", "approval_authority": AUTHORITY, "require_plan_challenge": False}}, "require_plan_challenge"),
        ({"planning_gate": {"approval_authority": AUTHORITY}}, "planner_provider and challenger_provider"),
        ({"planning_gate": {"planner_provider": "planner", "challenger_provider": "challenger"}}, "approval_authority"),
        ({"merging": {"mode": "hosted", "required_checks": ["ci"]}}, "merging.mode=pr_only"),
        ({"authorization": {"unattended_providers": ["planner"]}}, "authorized planning providers"),
    ],
)
def test_governed_sdd_profile_cannot_be_weakened(
    tmp_path: Path, overrides: dict[str, object], message: str
) -> None:
    _write(tmp_path, **overrides)

    with pytest.raises(ConfigValidationError, match=message):
        load_config(tmp_path)


def test_legacy_projects_remain_opt_in(tmp_path: Path) -> None:
    config = load_config(tmp_path)

    assert config.governance_profile is None
    assert config.require_approved_spec is False
    assert config.require_plan_challenge is False


def test_init_configures_governed_profile_from_authorized_installed_providers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = tmp_path / ".stagemesh"
    runtime.mkdir()
    (runtime / "config.json").write_text(
        json.dumps(
            {
                "providers": {
                    "codex": "codex",
                    "claude": "claude",
                    "offline": "offline",
                    "implementation-only": {"command": "worker", "capabilities": ["IMPLEMENT"]},
                    "missing-review-command": {
                        "command": "worker", "capabilities": ["REVIEW"], "review_command": "missing",
                    },
                },
                "authorization": {
                    "unattended_providers": ["codex", "claude", "offline", "implementation-only", "missing-review-command"],
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "stagemesh.providers.RuntimeCommandAdapter.check_stage_capacity",
        lambda adapter, _stage: "UNKNOWN" if adapter.name == "missing-review-command" else "AVAILABLE",
    )
    changed = _configure_governance_profile(
        tmp_path,
        "governed-sdd",
        planner_provider=None,
        challenger_provider=None,
        authority_id="project-owner:example",
        approver_id="github:owner",
        available_providers=("implementation-only", "missing-review-command", "claude", "codex"),
    )

    config = load_config(tmp_path)
    assert changed is True
    assert (config.planner_provider, config.challenger_provider) == ("claude", "codex")
    assert config.approval_authority is not None
    assert config.approval_authority.approver_id == "github:owner"
    assert _configure_governance_profile(
        tmp_path,
        "governed-sdd",
        planner_provider=None,
        challenger_provider=None,
        authority_id=None,
        approver_id=None,
        available_providers=("claude", "codex"),
    ) is False


def test_init_refuses_an_implementation_only_challenger_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("stagemesh.providers.RuntimeCommandAdapter.check_stage_capacity", lambda *_: "AVAILABLE")
    _write(tmp_path, providers={
        "planner": "planner",
        "challenger": {"command": "worker", "capabilities": ["IMPLEMENT"]},
    })
    config_path = tmp_path / ".stagemesh" / "config.json"
    before = config_path.read_bytes()
    with pytest.raises(ConfigValidationError, match="available REVIEW command: challenger"):
        _configure_governance_profile(
            tmp_path, "governed-sdd", planner_provider=None, challenger_provider=None,
            authority_id=None, approver_id=None, available_providers=("planner", "challenger"),
        )
    assert config_path.read_bytes() == before


def test_init_never_infers_accountable_authority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("stagemesh.providers.RuntimeCommandAdapter.check_stage_capacity", lambda *_: "AVAILABLE")
    runtime = tmp_path / ".stagemesh"
    runtime.mkdir()
    (runtime / "config.json").write_text(
        json.dumps(
            {
                "providers": {"codex": "codex", "claude": "claude"},
                "authorization": {"unattended_providers": ["codex", "claude"]},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigValidationError, match="accountable identity"):
        _configure_governance_profile(
            tmp_path,
            "governed-sdd",
            planner_provider=None,
            challenger_provider=None,
            authority_id=None,
            approver_id=None,
            available_providers=("claude", "codex"),
        )


def test_init_rejects_unavailable_explicit_governance_provider_without_writing(
    tmp_path: Path,
) -> None:
    runtime = tmp_path / ".stagemesh"
    runtime.mkdir()
    config_path = runtime / "config.json"
    original = json.dumps(
        {
            "providers": {"codex": "codex", "claude": "claude"},
            "authorization": {"unattended_providers": ["codex", "claude"]},
        }
    )
    config_path.write_text(original, encoding="utf-8")

    with pytest.raises(ConfigValidationError, match="installed and authorized"):
        _configure_governance_profile(
            tmp_path,
            "governed-sdd",
            planner_provider="codex",
            challenger_provider="claude",
            authority_id="project-owner:example",
            approver_id="github:owner",
            available_providers=("codex",),
        )

    assert config_path.read_text(encoding="utf-8") == original


def test_governed_init_canary_refuses_before_any_provider_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("stagemesh.config.detect_github_repository", lambda _project: None)
    monkeypatch.setattr(
        "stagemesh.cli._ensure_provider_registry",
        lambda _project: (
            False,
            ("planner", "challenger"),
            ("planner", "challenger"),
            (),
        ),
    )
    aliased_command = shlex.join([sys.executable, "-c", "raise SystemExit(99)"])
    project = _project(
        tmp_path,
        ["T-1"],
        config={
            "providers": {"planner": aliased_command, "challenger": aliased_command},
            "authorization": {"unattended_providers": ["planner", "challenger"]},
        },
    )

    code = main(
        [
            "--project",
            str(project),
            "init",
            "--allow-incomplete",
            "--governance-profile",
            "governed-sdd",
            "--planner-provider",
            "planner",
            "--challenger-provider",
            "challenger",
            "--approval-authority-id",
            "project-owner:example",
            "--approver-id",
            "github:owner",
        ]
    )
    captured = capsys.readouterr()

    assert code == 2
    assert "planner and challenger command identities must be different" in captured.err
    assert load_config(project).governance_profile != "governed-sdd"
    assert not (project / ".stagemesh" / "stagemesh.sqlite3").exists()
