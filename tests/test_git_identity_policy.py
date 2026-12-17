"""Git identity policy: StageMesh resolves the owner's identity, never writes one, and never fabricates contributors."""
from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_run_ready import _project

from stagemesh.attribution import attribution_for_worker
from stagemesh.autonomy.gitfacts import GitFacts
from stagemesh.git import GitValidationError, GitWorkspace
from stagemesh.git_identity import (
    AI_PROVIDER_EMAIL_DOMAINS,
    GitIdentityError,
    configured_identity,
    is_non_human_email,
    project_identity,
    sanitize_commit_message,
)
from stagemesh.workspaces import prepare_task_workspace

OWNER = ("Repository Owner", "repository.owner@example.test")
HUMAN = ("Human Contributor", "human.contributor@example.test")
PROVIDER_EMAILS = tuple(
    f"fixture@{domain}" for domain in sorted(AI_PROVIDER_EMAIL_DOMAINS)
)
PROVIDER_EMAIL = PROVIDER_EMAILS[0]
SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.mark.parametrize(
    "args",
    [
        ("reset", "--hard", "HEAD"),
        ("clean", "-fdq"),
        ("rebase", "main"),
        ("rebase", "--abort"),
        ("worktree", "remove", "--force", "somewhere"),
        ("worktree", "remove", "-f", "somewhere"),
        ("push", "--force-with-lease=refs/heads/main:abc", "origin", "HEAD:main"),
        ("push", "-f", "origin", "HEAD:main"),
        ("branch", "-D", "old"),
        ("branch", "-dr", "old"),
        ("update-ref", "-d", "refs/heads/old"),
        ("commit", "--amend", "--no-edit"),
    ],
)
def test_destructive_git_commands_require_an_explicit_reason(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    with pytest.raises(GitValidationError, match="requires an explicit destructive_reason"):
        GitWorkspace(tmp_path).run(*args, check=False)


@pytest.fixture(autouse=True)
def isolated_git_config(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No test here may read or write the real machine's git identity."""
    home = tmp_path_factory.mktemp("gitglobal")
    global_config = home / "gitconfig"
    global_config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(key, raising=False)
    return global_config


def _raw(path: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=path, text=True, capture_output=True, check=True).stdout.strip()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ident(path: Path, rev: str = "HEAD") -> tuple[str, str]:
    author, committer = _raw(path, "log", "-1", "--format=%an <%ae>%n%cn <%ce>", rev).splitlines()
    return author, committer


def _owner_repo(tmp_path: Path) -> Path:
    project = _project(tmp_path, ["T-1"])
    _raw(project, "config", "user.name", OWNER[0])  # the owner's own configuration, set before StageMesh ever runs
    _raw(project, "config", "user.email", OWNER[1])
    return project


# ---- StageMesh never writes or changes an identity -------------------------------------------------------------------------------


def test_source_never_writes_git_identity_config() -> None:
    pattern = re.compile(r"""config["',\s]+(--\w+["',\s]+)*["']?user\.(name|email)|["']user\.(name|email)=""")
    offenders = [
        f"{path.relative_to(SRC)}:{number}"
        for path in SRC.rglob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line) and "git_identity.py" not in path.name and "startswith(" not in line  # git.py only *detects* an inline -c override
    ]
    assert offenders == []


def test_task_worktree_creation_and_commits_leave_the_owners_git_configuration_untouched(tmp_path: Path, isolated_git_config: Path) -> None:
    project = _owner_repo(tmp_path)
    local_config, before_global = project / ".git" / "config", _digest(isolated_git_config)
    before_local = _digest(local_config)

    worktree = prepare_task_workspace(project, "T-1")
    (worktree / "change.txt").write_text("x\n", encoding="utf-8")
    GitWorkspace(worktree).commit_all("task change")

    assert _digest(local_config) == before_local and _digest(isolated_git_config) == before_global
    assert (_raw(project, "config", "user.name"), _raw(project, "config", "user.email")) == OWNER
    assert (_raw(worktree, "config", "user.name"), _raw(worktree, "config", "user.email")) == OWNER  # the shared config, still the owner's


def test_init_if_needed_does_not_write_an_identity_and_commits_use_the_synthetic_fallback_per_command(tmp_path: Path) -> None:
    repo = tmp_path / "fresh"
    git = GitWorkspace(repo)
    git.init_if_needed()
    assert configured_identity(repo) is None
    assert "[user]" not in (repo / ".git" / "config").read_text(encoding="utf-8")

    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    git.commit_all("first")

    assert _ident(repo) == ("StageMesh <stagemesh@stagemesh.invalid>", "StageMesh <stagemesh@stagemesh.invalid>")
    assert "[user]" not in (repo / ".git" / "config").read_text(encoding="utf-8")  # supplied for that one command only


def test_the_users_environment_identity_is_respected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _owner_repo(tmp_path)
    monkeypatch.setenv("GIT_AUTHOR_NAME", HUMAN[0])
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", HUMAN[1])
    (repo / "e.txt").write_text("e\n", encoding="utf-8")
    GitWorkspace(repo).commit_all("env identity")
    author, committer = _ident(repo)
    assert author == f"{HUMAN[0]} <{HUMAN[1]}>" and committer == f"{OWNER[0]} <{OWNER[1]}>"


# ---- provider-created commits ------------------------------------------------------------------------------------------------------


def test_provider_commits_carry_the_project_identity_and_no_fabricated_contributor(tmp_path: Path) -> None:
    project = _owner_repo(tmp_path)
    worktree = prepare_task_workspace(project, "T-1")
    (worktree / "p.txt").write_text("provider change\n", encoding="utf-8")

    GitWorkspace(worktree).commit_all(
        f"provider change\n\nCo-Authored-By: Automated Provider <{PROVIDER_EMAIL}>",
        attribution=attribution_for_worker("local-worker", "codex"),
    )

    author, committer = _ident(worktree)
    assert author == committer == f"{OWNER[0]} <{OWNER[1]}>"
    body = _raw(worktree, "log", "-1", "--format=%B")
    assert "co-authored-by" not in body.lower()
    assert all(domain not in body.lower() for domain in AI_PROVIDER_EMAIL_DOMAINS)
    assert "local-worker" not in _raw(worktree, "log", "--all", "--format=%an %ae %cn %ce")


def test_state_transplant_commits_are_committed_as_the_project_identity(tmp_path: Path) -> None:
    project = _owner_repo(tmp_path)
    head = _raw(project, "rev-parse", "HEAD")
    tree = _raw(project, "rev-parse", "HEAD^{tree}")
    sha = GitFacts(project).commit_tree(
        tree,
        head,
        f"rebuilt\n\nCo-authored-by: Provider Tool <{PROVIDER_EMAIL}>",
    )
    assert _ident(project, sha) == (f"{OWNER[0]} <{OWNER[1]}>", f"{OWNER[0]} <{OWNER[1]}>")
    assert "co-authored-by" not in _raw(project, "log", "-1", "--format=%B", sha).lower()


# ---- rebases and integrations -------------------------------------------------------------------------------------------------------


def test_rebase_preserves_a_genuine_contributors_authorship_and_commits_as_the_owner(tmp_path: Path) -> None:
    project = _owner_repo(tmp_path)
    base = _raw(project, "rev-parse", "HEAD")
    branch = _raw(project, "rev-parse", "--abbrev-ref", "HEAD")
    worktree = prepare_task_workspace(project, "T-1")

    (worktree / "human.txt").write_text("by a human contributor\n", encoding="utf-8")
    _raw(worktree, "add", "-A")
    subprocess.run(
        ["git", "-c", f"user.name={HUMAN[0]}", "-c", f"user.email={HUMAN[1]}", "commit", "-q", "-m", "human work\n\nCo-authored-by: Additional Contributor <additional.contributor@example.test>"],
        cwd=worktree, check=True,
    )
    (project / "main.txt").write_text("main advanced\n", encoding="utf-8")
    GitWorkspace(project).commit_all("main advanced")  # the integration ref moves

    result = GitWorkspace(worktree).run(
        "rebase",
        branch,
        destructive_reason="test the StageMesh-owned candidate rebase identity",
    )  # StageMesh's own rebase path (SerializedIntegrator uses git.run)

    assert result.returncode == 0 and _raw(worktree, "merge-base", "HEAD", base) == base
    author, committer = _ident(worktree)
    assert author == f"{HUMAN[0]} <{HUMAN[1]}>"  # the human keeps authorship
    assert committer == f"{OWNER[0]} <{OWNER[1]}>"  # the rebase is committed by the owner, not by a synthetic StageMesh identity
    assert "Co-authored-by: Additional Contributor <additional.contributor@example.test>" in _raw(worktree, "log", "-1", "--format=%B")  # a human trailer is untouched


# ---- refusing wrong identities --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "email",
    [
        "12345678+fixtureowner@users.noreply.github.com",  # an invented id belongs to a different GitHub account
        "Repository Owner 42+fixtureowner@users.noreply.github.com",  # name glued into the address
        "owner@@example.test",
        "",
    ],
)
def test_placeholder_or_malformed_identities_are_refused_before_any_commit(tmp_path: Path, email: str) -> None:
    project = _owner_repo(tmp_path)
    _raw(project, "config", "user.email", email)
    before = _raw(project, "rev-parse", "HEAD")
    (project / "x.txt").write_text("x\n", encoding="utf-8")

    if email == "":
        # an empty email is simply "not configured": the synthetic fallback applies
        GitWorkspace(project).commit_all("fallback")
        assert _ident(project)[0] == "StageMesh <stagemesh@stagemesh.invalid>"
        return
    with pytest.raises(GitIdentityError):
        GitWorkspace(project).commit_all("must not be created")
    assert _raw(project, "rev-parse", "HEAD") == before


def test_a_placeholder_identity_in_the_environment_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _owner_repo(tmp_path)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Repository Owner")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "12345678+fixtureowner@users.noreply.github.com")
    (project / "x.txt").write_text("x\n", encoding="utf-8")
    with pytest.raises(GitIdentityError):
        GitWorkspace(project).commit_all("must not be created")


def test_project_identity_prefers_the_owners_configuration_to_the_synthetic_one(tmp_path: Path) -> None:
    project = _owner_repo(tmp_path)
    identity = project_identity(project)
    assert (identity.name, identity.email, identity.source) == (*OWNER, "configured")


# ---- trailers -------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        f"Co-Authored-By: Automated Provider <{PROVIDER_EMAIL}>",
        "Co-authored-by: StageMesh <stagemesh@example.invalid>",
        "Co-authored-by: StageMesh codex worker local-worker <codex+local-worker@stagemesh.invalid>",
        f"Co-authored-by: Provider Tool <{PROVIDER_EMAILS[-1]}>",
        "Co-authored-by: Fixture User <12345678+fixtureuser@users.noreply.github.com>",
        "Co-authored-by: Fixture User <Fixture User 12345678+fixtureuser@users.noreply.github.com>",
        "Co-authored-by: no email at all",
    ],
)
def test_non_human_and_placeholder_coauthor_trailers_are_stripped(line: str) -> None:
    cleaned = sanitize_commit_message(f"Fix a thing\n\nBody text.\n\n{line}\n")
    assert "co-authored-by" not in cleaned.lower()
    assert cleaned.startswith("Fix a thing\n\nBody text.")


def test_genuine_human_coauthors_and_message_bodies_are_preserved() -> None:
    message = "Subject\n\nBody mentions Co-authored-by: in prose.\n\nCo-authored-by: Human Contributor <human.contributor@example.test>\n"
    assert sanitize_commit_message(message) == message
    assert not is_non_human_email(HUMAN[1]) and is_non_human_email(PROVIDER_EMAIL)


# ---- precedence: the owner's identity beats StageMesh's placeholder, wherever it is configured ------------------------------------------

LEGACY = ("StageMesh", "stagemesh@example.invalid")


def test_project_config_identity_wins_over_a_legacy_synthetic_local_identity(tmp_path: Path, isolated_git_config: Path) -> None:
    subprocess.run(["git", "config", "--file", str(isolated_git_config), "user.name", OWNER[0]], check=True)
    subprocess.run(["git", "config", "--file", str(isolated_git_config), "user.email", OWNER[1]], check=True)
    project = _project(tmp_path, ["T-1"])
    _raw(project, "config", "user.name", LEGACY[0])  # what older StageMesh versions wrote over the owner's identity
    _raw(project, "config", "user.email", LEGACY[1])
    identity = project_identity(project)
    assert (identity.name, identity.email, identity.source) == (*OWNER, "configured")


def test_fallback_identity_is_used_only_when_no_approved_identity_exists(tmp_path: Path) -> None:
    project = _project(tmp_path, ["T-1"])
    _raw(project, "config", "--unset", "user.name")  # the helper presets a test identity
    _raw(project, "config", "--unset", "user.email")
    assert project_identity(project).source == "synthetic"
    _raw(project, "config", "user.name", LEGACY[0])
    _raw(project, "config", "user.email", LEGACY[1])
    assert project_identity(project).source == "synthetic"  # a placeholder is not an approved identity
    _raw(project, "config", "user.name", OWNER[0])
    _raw(project, "config", "user.email", OWNER[1])
    assert project_identity(project).source == "configured"


def test_provider_environment_cannot_override_the_approved_identity(tmp_path: Path) -> None:
    from stagemesh.git_identity import provider_environment

    project = _owner_repo(tmp_path)
    hostile = {
        "GIT_AUTHOR_NAME": "Provider Tool A",
        "GIT_AUTHOR_EMAIL": PROVIDER_EMAILS[0],
        "GIT_COMMITTER_NAME": "Provider Tool B",
        "GIT_COMMITTER_EMAIL": PROVIDER_EMAILS[-1],
    }
    env = provider_environment(project, hostile)
    assert (env["GIT_AUTHOR_NAME"], env["GIT_AUTHOR_EMAIL"]) == OWNER
    assert (env["GIT_COMMITTER_NAME"], env["GIT_COMMITTER_EMAIL"]) == OWNER


def test_provider_environment_removes_desktop_bridges_and_is_headless() -> None:
    from stagemesh.git_identity import provider_environment

    inherited = {
        "PATH": "provider-path",
        "CODEX_HOME": "persistent-auth-config",
        "ANTHROPIC_API_KEY": "provider-credential",
        "BROWSER": "browser.exe",
        "BROWSER_USE_ACCESS_PIPE_PATH": r"\\.\pipe\browser-bridge",
        "CODEX_APP_TOOLS_PIPE_PATH": r"\\.\pipe\codex-app-tools",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "Codex Desktop",
        "CODEX_SESSION_ID": "desktop-session",
        "CODEX_THREAD_ID": "desktop-thread",
        "CODEX_TOOL_CALL_ID": "desktop-call",
        "EDITOR": "editor.exe",
        "VISUAL": "visual-editor.exe",
    }

    env = provider_environment(None, inherited)

    assert env["PATH"] == "provider-path"
    assert env["CODEX_HOME"] == "persistent-auth-config"
    assert env["ANTHROPIC_API_KEY"] == "provider-credential"
    assert not ({"BROWSER", "EDITOR", "VISUAL"} & env.keys())
    assert not any(key.startswith(("BROWSER_USE_ACCESS_", "CODEX_APP_")) for key in env)
    assert not (
        {
            "CODEX_APP_TOOLS_PIPE_PATH",
            "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
            "CODEX_SESSION_ID",
            "CODEX_THREAD_ID",
            "CODEX_TOOL_CALL_ID",
        }
        & env.keys()
    )
    assert env["STAGEMESH_PROVIDER_PROCESS"] == "1"
    assert env["STAGEMESH_NO_DESKTOP"] == "1"
    assert env["CI"] == "true"
    assert env["NO_COLOR"] == "1"


def test_provider_environment_excludes_coordinator_github_credentials() -> None:
    from stagemesh.git_identity import provider_environment

    private_keys = ("stagemesh_github_token", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    configured = dict.fromkeys(private_keys, "synthetic-coordinator-secret")
    configured["PROVIDER_SESSION_MARKER"] = "existing-sign-in"
    for provider in ("grok", "claude", "codex", "agy"):
        child = provider_environment(base=configured, provider_name=provider)
        assert all(key not in child for key in private_keys)
        assert child["PROVIDER_SESSION_MARKER"] == "existing-sign-in"
    assert configured["stagemesh_github_token"] == "synthetic-coordinator-secret"


def test_grok_provider_environment_disables_unattached_agent_home_capabilities() -> None:
    from stagemesh.git_identity import provider_environment

    inherited = {
        "PATH": "provider-path",
        "GROK_AUTH_PATH": "persistent-auth",
        "GROK_CLAUDE_SKILLS_ENABLED": "true",
        "GROK_CURSOR_MCPS_ENABLED": "true",
        "GROK_CODEX_SESSIONS_ENABLED": "true",
    }

    grok = provider_environment(None, inherited, provider_name="grok")
    claude = provider_environment(None, inherited, provider_name="claude")

    assert grok["GROK_AUTH_PATH"] == "persistent-auth"
    assert all(
        grok[f"GROK_{vendor}_{surface}_ENABLED"] == "false"
        for vendor in ("CLAUDE", "CODEX", "CURSOR")
        for surface in ("AGENTS", "HOOKS", "MCPS", "RULES", "SESSIONS", "SKILLS")
    )
    assert claude["GROK_CLAUDE_SKILLS_ENABLED"] == "true"
    assert claude["GROK_CURSOR_MCPS_ENABLED"] == "true"


def test_codex_windows_provider_environment_drops_batch_pwsh_shims_until_native_pwsh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stagemesh import git_identity

    win_ps = tmp_path / "WindowsPowerShell"
    win_ps.mkdir()
    (win_ps / "powershell.exe").write_bytes(b"")
    shim_dir = tmp_path / "WindowsApps"
    shim_dir.mkdir()
    (shim_dir / "pwsh.cmd").write_text("@echo off\r\n", encoding="utf-8")
    pwsh7_dir = tmp_path / "PowerShell7"
    pwsh7_dir.mkdir()
    (pwsh7_dir / "pwsh.exe").write_bytes(b"")

    monkeypatch.setattr(git_identity, "os", SimpleNamespace(name="nt", environ=git_identity.os.environ))
    shim_only = {
        "Path": f'{win_ps};"{shim_dir}";{shim_dir}',
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
    }
    codex_env = git_identity.provider_environment(None, shim_only, provider_name="codex")
    claude_env = git_identity.provider_environment(None, shim_only, provider_name="claude")
    assert codex_env["Path"] == str(win_ps)
    assert claude_env["Path"] == shim_only["Path"]

    native_first = {
        "PATH": f"{pwsh7_dir};{shim_dir};{win_ps}",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
    }
    preserved = git_identity.provider_environment(None, native_first, provider_name="codex")
    assert preserved["PATH"] == native_first["PATH"]

    shim_before_native = {
        "PATH": f"{shim_dir};{pwsh7_dir};{win_ps}",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
    }
    promoted = git_identity.provider_environment(None, shim_before_native, provider_name="codex")
    assert promoted["PATH"] == f"{pwsh7_dir};{win_ps}"


def test_doctor_reports_the_effective_identity(tmp_path: Path) -> None:
    from stagemesh.git_identity import identity_report

    project = _project(tmp_path, ["T-1"])
    _raw(project, "config", "user.name", LEGACY[0])
    _raw(project, "config", "user.email", LEGACY[1])
    report = identity_report(project)
    assert report["status"] == "synthetic" and report["email"] == "stagemesh@stagemesh.invalid" and "ignored placeholder" in report["problem"]
    _raw(project, "config", "user.name", OWNER[0])
    _raw(project, "config", "user.email", OWNER[1])
    report = identity_report(project)
    assert (report["status"], report["name"], report["email"], report["origin"]) == ("ok", *OWNER, "git config")
    assert report["problem"] is None


def test_candidate_commits_and_snapshots_use_the_effective_approved_identity(tmp_path: Path, isolated_git_config: Path) -> None:
    subprocess.run(["git", "config", "--file", str(isolated_git_config), "user.name", OWNER[0]], check=True)
    subprocess.run(["git", "config", "--file", str(isolated_git_config), "user.email", OWNER[1]], check=True)
    project = _project(tmp_path, ["T-1"])
    _raw(project, "config", "user.name", LEGACY[0])
    _raw(project, "config", "user.email", LEGACY[1])
    worktree = prepare_task_workspace(project, "T-1")
    (worktree / "c.txt").write_text("candidate\n", encoding="utf-8")
    GitWorkspace(worktree).commit_all("candidate")
    assert _ident(worktree) == (f"{OWNER[0]} <{OWNER[1]}>",) * 2
    (worktree / "s.txt").write_text("snapshot\n", encoding="utf-8")
    snap = GitFacts(project).snapshot_worktree(worktree, "snapshot")
    assert _ident(worktree, snap) == (f"{OWNER[0]} <{OWNER[1]}>",) * 2


def test_stale_runtime_warning_is_actionable_and_quiet_when_current(tmp_path) -> None:
    from stagemesh.cli import stale_runtime_warning

    pkg = tmp_path / "src" / "stagemesh"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    warning = stale_runtime_warning(tmp_path, "0.1.0")
    assert warning and "bootstrap_stagemesh.py" in warning and "9.9.9" in warning
    assert stale_runtime_warning(tmp_path, "9.9.9") is None
    assert stale_runtime_warning(tmp_path / "missing", "0.1.0") is None


def test_stale_runtime_warning_checks_configured_pyproject_version(tmp_path) -> None:
    from stagemesh.cli import stale_runtime_warning

    pkg = tmp_path / "src" / "stagemesh"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "stagemesh"\nversion = "0.2.0"\n', encoding="utf-8")
    warning = stale_runtime_warning(tmp_path, "0.1.0")
    assert warning and "configured version 0.2.0" in warning and "bootstrap_stagemesh.py" in warning
    assert stale_runtime_warning(tmp_path, "0.2.0") is not None  # __init__ still says 0.1.0
    (pkg / "__init__.py").write_text('__version__ = "0.2.0"\n', encoding="utf-8")
    assert stale_runtime_warning(tmp_path, "0.2.0") is None


def test_stale_runtime_warning_quiet_for_normal_installed_package(tmp_path) -> None:
    from stagemesh.cli import stale_runtime_warning

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "my-host-app"\nversion = "2.0.0"\n', encoding="utf-8")
    assert stale_runtime_warning(tmp_path, "0.1.0") is None

    (tmp_path / "pyproject.toml").write_text('[build-system]\nrequires = ["setuptools"]\n', encoding="utf-8")
    assert stale_runtime_warning(tmp_path, "0.1.0") is None

