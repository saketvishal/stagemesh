"""Provider authorization: installing a CLI must never authorize its use, and the boundary holds under fallback and substitution.

These reproduce the 2026-10-24 incident: a fresh sandbox had no pools, so when Codex failed the built-in fallback chain dispatched
unauthorized `grok` and `agy` reviews.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from stagemesh import provider_authorization as pa
from stagemesh.capacity import CapacityKind
from stagemesh.config import ConfigValidationError, load_config
from stagemesh.persistence import Store
from stagemesh.provider_pool import IMPLEMENT, REVIEW, ProviderPool, default_pools
from stagemesh.providers import RuntimeCommandAdapter, adapters_from_config


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("STAGEMESH_CODEX_CMD", "STAGEMESH_CLAUDE_CMD", "STAGEMESH_GROK_CMD", "STAGEMESH_AGY_CMD", pa.UNATTENDED_ENV):
        monkeypatch.delenv(name, raising=False)


def project_with(tmp_path: Path, config: dict | None) -> Path:
    (tmp_path / ".stagemesh").mkdir()
    if config is not None:
        (tmp_path / ".stagemesh" / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return tmp_path


def pool_for(tmp_path: Path, config: dict | None, monkeypatch, available: set[str]) -> tuple[ProviderPool, Store]:
    project = project_with(tmp_path, config)
    cfg = load_config(project)
    adapters = adapters_from_config(cfg)
    monkeypatch.setattr("stagemesh.provider_pool._stage_capacity", lambda adapter, capability: CapacityKind.AVAILABLE if adapter.name in available else CapacityKind.UNKNOWN)
    names = [a.name for a in adapters]
    pools = default_pools(names, cfg.stage_routes, cfg.provider_pools)
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    return ProviderPool(adapters, pools, require_independent=True), store


def test_incident_default_sandbox_unattended_has_no_eligible_provider_without_an_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    pool, store = pool_for(tmp_path, {"routing": {"require_independent_review": True}}, monkeypatch, {"codex", "claude", "grok", "agy"})
    for stage in (IMPLEMENT, REVIEW):
        verdicts = pool.evaluate(store, stage)
        assert verdicts and not any(v.eligible for v in verdicts)
        assert all(v.reason.startswith("not_authorized") for v in verdicts)


def test_allowlist_keeps_grok_and_agy_out_even_when_codex_is_down(tmp_path, monkeypatch):
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    config = {"authorization": {"unattended_providers": ["codex", "claude"]}}
    pool, store = pool_for(tmp_path, config, monkeypatch, {"claude", "grok", "agy"})  # codex unavailable
    review = {v.provider: v for v in pool.evaluate(store, REVIEW, implementer="claude")}
    assert not any(v.eligible for v in review.values())  # nobody independent is left: a blocker, never a substitution
    assert review["grok"].reason.startswith("not_authorized") and review["agy"].reason.startswith("not_authorized")
    implement = {v.provider: v.eligible for v in pool.evaluate(store, IMPLEMENT)}
    assert implement["claude"] and not implement["grok"] and not implement["agy"]


def test_recovery_between_authorized_providers_keeps_review_independence(tmp_path, monkeypatch):
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    config = {"authorization": {"unattended_providers": ["codex", "claude"]}}
    pool, store = pool_for(tmp_path, config, monkeypatch, {"codex", "claude", "grok", "agy"})
    codex_implemented = {v.provider for v in pool.evaluate(store, REVIEW, implementer="codex") if v.eligible}
    claude_implemented = {v.provider for v in pool.evaluate(store, REVIEW, implementer="claude") if v.eligible}
    assert codex_implemented == {"claude"} and claude_implemented == {"codex"}


@pytest.mark.parametrize("method", ["execute", "review_candidate"])
def test_execution_boundary_refuses_an_unauthorized_provider_without_running_it(tmp_path, monkeypatch, method):
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    project = project_with(tmp_path, {"authorization": {"unattended_providers": ["codex", "claude"]}})
    marker = tmp_path / "ran.txt"
    adapter = RuntimeCommandAdapter("grok", (sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"))
    if method == "execute":
        result = adapter.execute(Store(project / ".stagemesh" / "stagemesh.sqlite3"), "T-1", None, project)
        assert "provider_not_authorized" in str(result.failure_reason)
    else:
        assert "provider_not_authorized" in adapter.review_candidate("Review candidate", project, "0" * 40)
    assert not marker.exists()


def test_unattended_execution_fails_closed_without_an_allowlist_or_with_an_unreadable_config(tmp_path, monkeypatch):
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    project = project_with(tmp_path, None)
    assert pa.refusal(project, "codex", ("codex", "exec"))
    (project / ".stagemesh" / "config.json").write_text("{not json", encoding="utf-8")
    assert pa.refusal(project, "codex", ("codex", "exec"))


@pytest.mark.parametrize(
    "name, argv",
    [
        ("codex", ("grok", "--permission-mode", "acceptEdits")),  # provider substitution
        ("codex", ("cmd", "/c", "agy")),  # wrapper
        ("claude", ("powershell", "-File", "claude.ps1")),
        ("claude", ("npx", "agy")),
        ("helper", ("python", "run.py", "agy")),  # custom name wrapping a real CLI
    ],
)
def test_substitutions_and_wrappers_are_rejected(name, argv):
    assert pa.denial(name, argv, allowed={"codex", "claude", "helper"}, unattended=True)


@pytest.mark.parametrize("argv", [("codex",), ("C:/Users/x/bin/codex.exe", "exec", "--model", "m"), ("codex.cmd", "exec")])
def test_the_genuine_cli_is_accepted(argv):
    assert pa.denial("codex", argv, allowed={"codex"}, unattended=True) is None


def test_env_override_pointing_at_another_cli_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    monkeypatch.setenv("STAGEMESH_CODEX_CMD", "grok --always-approve")
    cfg = load_config(project_with(tmp_path, {"authorization": {"unattended_providers": ["codex", "claude"]}}))
    adapters = {a.name: a for a in adapters_from_config(cfg)}
    assert adapters["codex"].denied and "grok" in adapters["codex"].denied


def test_optional_providers_remain_supported_with_explicit_authorization_and_interactively(tmp_path, monkeypatch):
    cfg = load_config(project_with(tmp_path, None))  # interactive, no allowlist: unchanged behaviour
    assert all(a.denied is None for a in adapters_from_config(cfg))
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    cfg = load_config(tmp_path, tmp_path / ".stagemesh" / "config.json") if False else cfg
    (tmp_path / ".stagemesh" / "config.json").write_text(json.dumps({"authorization": {"unattended_providers": ["codex", "agy"]}}), encoding="utf-8")
    denied = {a.name: a.denied for a in adapters_from_config(load_config(tmp_path))}
    assert denied["agy"] is None and denied["codex"] is None and denied["grok"] and denied["claude"]


def test_allowlist_must_name_known_providers(tmp_path):
    project = project_with(tmp_path, {"authorization": {"unattended_providers": ["codex", "typo"]}})
    with pytest.raises(ConfigValidationError):
        load_config(project)
    (project / ".stagemesh" / "config.json").write_text(json.dumps({"authorization": {"unattended_providers": []}}), encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        load_config(project)


def test_a_stale_adapter_cannot_outlive_a_changed_authorization(tmp_path, monkeypatch):
    """Retries, crash recovery and scheduler restarts re-read the project's authorization at the moment of dispatch."""
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    project = project_with(tmp_path, {"authorization": {"unattended_providers": ["codex", "claude"]}})
    marker = tmp_path / "ran.txt"
    adapter = RuntimeCommandAdapter("claude", (sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"))
    assert pa.refusal(project, "claude", ("claude", "-p")) is None  # authorized as installed
    (project / ".stagemesh" / "config.json").write_text(json.dumps({"authorization": {"unattended_providers": ["codex"]}}), encoding="utf-8")
    assert "provider_not_authorized" in adapter.review_candidate("Review candidate", project, "0" * 40)
    assert not marker.exists()


def test_driver_refuses_real_providers_without_an_allowlist_and_unverifiable_billing(tmp_path, monkeypatch):
    from stagemesh.cli import _real_provider_auth_blockers

    project = project_with(tmp_path, {"routing": {"require_independent_review": True}})
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    assert any("no explicit provider allowlist" in b for b in _real_provider_auth_blockers(project))
    (project / ".stagemesh" / "config.json").write_text(json.dumps({"authorization": {"unattended_providers": ["codex", "grok"]}}), encoding="utf-8")
    from stagemesh import provider_auth

    monkeypatch.setattr(provider_auth, "check", lambda names=None, **kw: {"ok": True, "blockers": []})
    assert any("grok" in b and "cannot be verified" in b for b in _real_provider_auth_blockers(project))


@pytest.mark.parametrize(
    "argv, model",
    [
        (("codex", "exec", "--model", "m1"), "m1"),
        (("codex", "exec", "-m", "m2"), "m2"),
        (("codex", "exec", "--model=m3"), "m3"),
        (("codex", "exec", "-c", 'model="m4"'), "m4"),
        (("codex", "exec", "--sandbox", "workspace-write"), None),
    ],
)
def test_pinned_model_is_read_from_the_command(argv, model):
    assert pa.pinned_model(argv) == model


@pytest.mark.parametrize("arguments, expected", [
    (["--", "--model", "prompt-text"], None),
    (["--model", "--sandbox", "workspace-write"], None),
    (["--model", "first", "--model", "second"], None),
    (["--model", "same", "-m", "same"], None),
    (["--model", "valid", "--model"], None),
    (["--model", "valid", "--model="], None),
    (["--model", "valid", "-c", "model="], None),
    (["--model", "valid", "-c", "model=\"broken"], None),
    (["--model", "valid", "--config"], None),
    (["--model", "valid", "--config", "malformed"], None),
    (["-cmodel=approved"], "approved"),
    (["--config=model=approved"], "approved"),
    (["--config", "model='approved'"], "approved"),
    (["-c", 'model="approved"'], "approved"),
    (["-c", 'model="approved\\u002dname"'], "approved-name"),
    (["-c", 'model="broken'], None),
    (["-c", "model='broken"], None),
    (["-c", 'model="approved" trailing'], None),
    (["-c", 'model="approved"\nother="value"'], None),
    (["-c", "model=--sandbox"], None),
    (["--model", "valid", "--config=model=other"], None),
    (["-c", "model_reasoning_effort=high"], None),
    (["-c", "model_provider=elsewhere"], None),
    (["--model", "valid", "-c", "model_reasoning_effort=high"], "valid"),
    (["-c", "unrelated=--model", "value"], None),
    (["--model", "valid", "--", "--model", "prompt-text"], "valid"),
    (["--model", "--model=accidental"], None),
    (["--model", "'literal-quotes'"], None),
    (["--model", " approved "], None),
    (["--model= approved "], None),
    (["-m", "approved "], None),
    (["-c", " model = approved "], "approved"),
    (["-c", "model=123"], None),
    (["--config=model=true"], None),
    (["-cmodel=2026-01-01"], None),
    (["-c", 'model="123"'], "123"),
    (["--model", "123"], "123"),
])
def test_model_pin_extraction_is_conservative(arguments, expected):
    assert pa.pinned_model(["codex", "exec", *arguments]) == expected


def test_model_pin_never_reads_executable_as_an_option():
    assert pa.pinned_model(["--model", "not-a-pin"]) is None
    assert pa.pinned_model(["--model=not-a-pin"]) is None


@pytest.mark.parametrize("arguments", [
    "-- --model prompt-text",
    "--model --sandbox workspace-write",
    "--model first --model second",
])
def test_false_model_pins_block_startup_and_report_unknown(tmp_path, monkeypatch, capsys, arguments):
    from stagemesh import provider_auth
    from stagemesh.cli import _real_provider_auth_blockers, main

    def no_process(*args, **kwargs):
        pytest.fail("model-pin inspection must not launch a process")

    monkeypatch.setattr("subprocess.Popen", no_process)
    monkeypatch.setattr("stagemesh.config.detect_github_repository", lambda project: None)
    monkeypatch.setattr(provider_auth, "check", lambda names=None, **kw: {"ok": True, "blockers": []})
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    project = project_with(tmp_path, {
        "authorization": {"unattended_providers": ["codex"]},
        "providers": {"codex": f"codex exec {arguments}"},
    })
    assert any("model is not pinned" in item for item in _real_provider_auth_blockers(project))
    assert main(["--project", str(project), "provider-authorization"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["model_calls_made"] == 0
    provider, = report["providers"]
    assert all(stage["model"] is None for stage in provider["stages"].values())


def test_attached_model_pins_reach_each_stage_report_without_invocation(tmp_path, monkeypatch, capsys):
    from stagemesh import provider_auth
    from stagemesh.cli import _real_provider_auth_blockers, main

    def no_process(*args, **kwargs):
        pytest.fail("model-pin inspection must not launch a process")

    monkeypatch.setattr("subprocess.Popen", no_process)
    monkeypatch.setattr("stagemesh.config.detect_github_repository", lambda project: None)
    monkeypatch.setattr(provider_auth, "check", lambda names=None, **kw: {"ok": True, "blockers": []})
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    project = project_with(tmp_path, {
        "authorization": {"unattended_providers": ["codex"]},
        "providers": {"codex": {
            "command": "codex exec --model fallback",
            "implement_command": "codex exec -cmodel=builder",
            "review_command": "codex exec --config=model=reviewer",
        }},
    })
    assert _real_provider_auth_blockers(project) == []
    assert main(["--project", str(project), "provider-authorization"]) == 0
    report = json.loads(capsys.readouterr().out)
    provider, = report["providers"]
    assert report["model_calls_made"] == 0
    assert provider["stages"]["code"]["model"] == "builder"
    assert provider["stages"]["review"]["model"] == "reviewer"


def test_unpinned_codex_model_blocks_unattended_startup(tmp_path, monkeypatch):
    """First live failure: no `--model`, so the CLI default (rejected for ChatGPT sign-in) applied."""
    from stagemesh import provider_auth
    from stagemesh.cli import _real_provider_auth_blockers

    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    monkeypatch.setattr(provider_auth, "check", lambda names=None, **kw: {"ok": True, "blockers": []})
    project = project_with(tmp_path, {"authorization": {"unattended_providers": ["codex", "claude"]}})
    assert any("model is not pinned" in b for b in _real_provider_auth_blockers(project))
    (project / ".stagemesh" / "config.json").write_text(
        json.dumps({
            "authorization": {"unattended_providers": ["codex", "claude"]},
            "providers": {
                "codex": {"command": "codex exec --model known-good --sandbox workspace-write", "capabilities": ["IMPLEMENT", "REVIEW"]},
                "claude": "claude -p",
            },
        }),
        encoding="utf-8",
    )
    assert _real_provider_auth_blockers(project) == []


def test_provider_authorization_report_lists_only_authorized_providers(tmp_path, capsys):
    from stagemesh.cli import main

    project = project_with(tmp_path, {
        "authorization": {"unattended_providers": ["codex", "claude"]},
        "providers": {
            "codex": {"command": "codex exec --model known-good", "capabilities": ["IMPLEMENT", "REVIEW"]},
            "claude": "claude -p",
        },
    })
    assert main(["--project", str(project), "provider-authorization"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["model_calls_made"] == 0 and report["allowlist"] == ["codex", "claude"]
    authorized = {p["provider"] for p in report["providers"] if p["authorized"]}
    assert authorized == {"codex", "claude"}
    assert all("grok" not in names and "agy" not in names for names in report["unattended_pools"].values())
    codex = next(p for p in report["providers"] if p["provider"] == "codex")
    assert codex["stages"]["code"]["model"] == "known-good"


def test_provider_authorization_reports_the_same_stage_pools_as_dispatch(tmp_path, capsys):
    from stagemesh.cli import main

    project = project_with(tmp_path, {
        "authorization": {"unattended_providers": ["claude", "codex"]},
        "providers": {
            "claude": {"command": "claude -p", "capabilities": ["IMPLEMENT"]},
            "codex": {"command": "codex exec --model reviewer", "capabilities": ["REVIEW"]},
        },
        "routing": {"pools": {"IMPLEMENT": ["claude", "codex"], "REVIEW": ["codex", "claude"]}},
    })
    assert main(["--project", str(project), "provider-authorization"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["model_calls_made"] == 0
    assert report["unattended_pools"] == {"IMPLEMENT": ["claude"], "REVIEW": ["codex"]}


@pytest.mark.parametrize(
    "argv",
    [
        ("./codex", "exec"),  # a script committed in the repository
        ("../x/claude", "-p"),
        ("\\\\evil\\share\\codex.exe",),
        ("C:\\evil\\codex.bat",),
        ("/tmp/x/codex.ps1",),
    ],
)
def test_a_file_that_merely_borrows_the_name_is_rejected(argv, tmp_path):
    name = "codex" if "codex" in argv[0] else "claude"
    assert pa.denial(name, argv, allowed={"codex", "claude"}, unattended=True, project=tmp_path)


def test_executables_inside_the_project_or_its_worktrees_are_rejected(tmp_path):
    inside = tmp_path / ".stagemesh" / "worktrees" / "t" / "codex"
    assert pa.denial("codex", (str(inside), "exec"), allowed={"codex"}, unattended=True, project=tmp_path)
    outside = tmp_path.parent / "elsewhere" / "codex"
    assert pa.denial("codex", (str(outside), "exec"), allowed={"codex"}, unattended=True, project=tmp_path) is None


def test_custom_provider_cannot_hide_a_real_cli_inside_a_shell_string():
    assert pa.denial("mine", ("sh", "-c", "grok -p x"), allowed={"mine"}, unattended=True)
    assert pa.denial("mine", ("python", "mock.py"), allowed={"mine"}, unattended=True) is None


def test_adapter_built_under_an_allowlist_stays_bound_when_the_config_becomes_unreadable(tmp_path, monkeypatch):
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    project = project_with(tmp_path, {"authorization": {"unattended_providers": ["codex"]}})
    (project / ".stagemesh" / "config.json").write_text("{broken", encoding="utf-8")
    assert pa.refusal(project, "grok", ("grok",), build_time_allowed=("codex",))
    monkeypatch.delenv(pa.UNATTENDED_ENV)
    assert pa.refusal(project, "grok", ("grok",), build_time_allowed=("codex",))  # even outside unattended mode


@pytest.mark.parametrize("change", ["delete_file", "delete_section", "delete_allowlist"])
def test_bound_adapter_fails_closed_when_authorization_disappears_interactively(tmp_path, monkeypatch, change):
    monkeypatch.delenv(pa.UNATTENDED_ENV, raising=False)
    project = project_with(tmp_path, {"authorization": {"unattended_providers": ["codex"]}})
    config = project / ".stagemesh" / "config.json"
    if change == "delete_file":
        config.unlink()
    else:
        config.write_text(json.dumps({} if change == "delete_section" else {"authorization": {}}), encoding="utf-8")
    assert pa.refusal(project, "codex", ("codex", "exec"), build_time_allowed=("codex",))
    assert pa.refusal(project, "grok", ("grok",), build_time_allowed=("codex",))


def test_live_smoke_of_an_authorized_adapter_works_unattended_and_a_denied_one_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv(pa.UNATTENDED_ENV, "1")
    temp_project = project_with(tmp_path, None)  # a smoke project has no allowlist of its own
    with pa.pre_authorized(["codex"]):
        assert pa.refusal(temp_project, "codex", ("codex", "exec")) is None
        assert pa.refusal(temp_project, "grok", ("grok",))
    assert pa.refusal(temp_project, "codex", ("codex", "exec"))


def test_bare_name_resolving_into_the_project_or_via_relative_path_is_refused(tmp_path, monkeypatch):
    import os
    import stat

    from stagemesh import provider_authorization as pa

    proj = tmp_path / "proj"
    (proj / "bin").mkdir(parents=True)
    fake = proj / "bin" / ("codex.cmd" if os.name == "nt" else "codex")
    fake.write_text("@echo off\r\n" if os.name == "nt" else "#!/bin/sh\necho x\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(proj / "bin") + os.pathsep + os.environ["PATH"])
    assert "inside the project" in pa.denial("codex", ["codex", "exec"], {"codex"}, unattended=True, project=proj)
    monkeypatch.setenv("PATH", "bin" + os.pathsep + os.environ["PATH"])
    assert "relative PATH entry" in pa.denial("codex", ["codex", "exec"], {"codex"}, unattended=True, project=proj)
    # a relative entry that does not contain the executable is harmless (common on Windows: unexpanded or odd PATH entries)
    monkeypatch.setenv("PATH", "nothing-here" + os.pathsep + str(tmp_path / "elsewhere") + os.pathsep + os.environ["PATH"])
    (tmp_path / "elsewhere").mkdir()
    ok = tmp_path / "elsewhere" / fake.name
    ok.write_text(fake.read_text())
    ok.chmod(ok.stat().st_mode | stat.S_IXUSR)
    assert pa.denial("codex", ["codex", "exec"], {"codex"}, unattended=True, project=proj) is None


def test_empty_model_value_is_not_a_pin():
    from stagemesh import provider_authorization as pa

    for argv in (["codex", "--model", ""], ["codex", "--model="], ["codex", "-c", "model="], ["codex", "-m", "  "]):
        assert pa.pinned_model(argv) is None
    assert pa.pinned_model(["codex", "-m", "gpt-x"]) == "gpt-x"


def test_custom_provider_in_a_directory_named_like_a_cli_is_not_a_wrapper():
    from stagemesh import provider_authorization as pa

    assert pa.denial("mock", ["/home/claude/venv/bin/python", "/home/claude/x/mock.py"], {"mock"}, unattended=True) is None
    assert pa.denial("mock", ["sh", "-c", "codex exec"], {"mock"}, unattended=True)
    assert pa.denial("mock", ["/opt/bin/codex.exe"], {"mock"}, unattended=True)


@pytest.mark.parametrize("extra", [
    ["--profile", "secret-profile"], ["--profile=secret-profile"], ["-p", "secret-profile"], ["-psecret-profile"],
    ["--oss"], ["--oss=true"], ["--local-provider", "secret-provider"], ["--local-provider=secret-provider"],
    ["-c", 'model_provider="secret-provider"'], ["-cmodel_provider=secret-provider"],
    ["--config", 'model_providers.secret.api_key="secret-value"'], ["--config=model_provider=secret-provider"],
    ["-c", "unknown=secret-value"], ["-c", "model"], ["-c"], ["--config"], ["--config="],
    ["-c", "model="], ["-c", "features.code_mode_host= "],
])
def test_unattended_codex_cannot_select_an_unprobed_account_context(extra):
    argv = ["codex", "exec", "--model", "known", *extra]
    refusal = pa.denial("codex", argv, {"codex"}, unattended=True)
    assert refusal and "unattended codex" in refusal
    assert "secret" not in refusal  # argument values may be credentials
    assert pa.denial("codex", argv, {"codex"}, unattended=False) is None


@pytest.mark.parametrize("extra", [
    ["--settings", '{"apiKeyHelper":"secret-helper"}'], ["--settings=secret-file.json"],
    ["--setting-sources", "secret-source"], ["--setting-sources=secret-source"],
])
def test_unattended_claude_cannot_select_unprobed_settings(extra):
    argv = ["claude", "-p", *extra]
    refusal = pa.denial("claude", argv, {"claude"}, unattended=True)
    assert refusal and "login-state proof does not cover it" in refusal
    assert "secret" not in refusal
    assert pa.denial("claude", argv, {"claude"}, unattended=False) is None


@pytest.mark.parametrize("argv", [
    ["codex", "exec", "--model", "known", "-c", "features.code_mode_host=true"],
    ["codex", "exec", "-c", 'model="known"', "--config=model_reasoning_effort=high"],
    ["codex", "exec", "-cmodel=known", "--config", "features.code_mode_host=false"],
    ["codex", "exec", "--", "--profile", "prompt-content"],
    ["claude", "-p", "--", "--settings=prompt-content"],
])
def test_unattended_known_model_and_feature_pins_and_positional_prompt_content_remain_supported(argv):
    assert pa.denial(argv[0], argv, {argv[0]}, unattended=True) is None
