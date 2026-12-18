from __future__ import annotations

import subprocess
from pathlib import Path

from stagemesh import git as git_module
from stagemesh.git import GitWorkspace


def test_git_never_waits_on_a_credential_prompt(tmp_path: Path, monkeypatch) -> None:
    seen: dict[str, str] = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    monkeypatch.delenv("GCM_INTERACTIVE", raising=False)
    monkeypatch.setattr(git_module.subprocess, "run", fake_run)
    GitWorkspace(tmp_path).run("status", check=False)
    assert seen["GIT_TERMINAL_PROMPT"] == "0" and seen["GCM_INTERACTIVE"] == "never"


def test_an_explicit_prompt_setting_from_the_caller_is_respected(tmp_path: Path, monkeypatch) -> None:
    seen: dict[str, str] = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(git_module.subprocess, "run", fake_run)
    GitWorkspace(tmp_path).run("status", check=False, env={"GIT_TERMINAL_PROMPT": "1"})
    assert seen["GIT_TERMINAL_PROMPT"] == "1"


def test_inherited_prompt_settings_cannot_reenable_a_credential_prompt(tmp_path: Path, monkeypatch) -> None:
    seen: dict[str, str] = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    monkeypatch.setenv("GCM_INTERACTIVE", "always")
    monkeypatch.setattr(git_module.subprocess, "run", fake_run)
    GitWorkspace(tmp_path).run("status", check=False)
    assert seen["GIT_TERMINAL_PROMPT"] == "0" and seen["GCM_INTERACTIVE"] == "never"
