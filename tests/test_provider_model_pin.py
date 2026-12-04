from __future__ import annotations

import json
import os
import shlex
import stat
import sys
from pathlib import Path

import pytest

from stagemesh import cli, config_edit, provider_model_pin
from stagemesh.config import load_config
from stagemesh.provider_authorization import pinned_model
from stagemesh.providers import _command_and_input, adapters_from_config


def _stub_codex(directory: Path, content: bytes) -> Path:
    directory.mkdir()
    path = directory / ("codex.exe" if os.name == "nt" else "codex")
    path.write_bytes(content)
    path.chmod(0o755)
    return path


@pytest.fixture
def project(tmp_path: Path, monkeypatch):
    project_config = tmp_path / "project" / ".stagemesh" / "config.json"
    project_config.parent.mkdir(parents=True)
    project_config.write_text(json.dumps({
        "providers": {
            "codex": {"command": "codex exec --model default-model", "review_command": "codex exec --model=old-model"},
            "claude": "claude -p",
        },
        "authorization": {"unattended_providers": ["codex", "claude"]},
        "routing": {"pools": {"IMPLEMENT": ["claude"], "REVIEW": ["codex"]}},
        "other": {"value": "preserve"},
    }), encoding="utf-8")
    monkeypatch.delenv("STAGEMESH_CODEX_CMD", raising=False)
    monkeypatch.delenv("STAGEMESH_CLAUDE_CMD", raising=False)
    tools = _stub_codex(tmp_path / "tools", b"inert Codex fixture")
    monkeypatch.setenv("PATH", str(tools.parent))
    return project_config


def _run(project: Path, capsys, model="new-model", *, revision=None, stage="REVIEW", provider="codex"):
    command = [
        "--project", str(project.parent.parent), "provider", "pin-model",
        "--provider", provider, "--stage", stage, "--model", model,
    ]
    if revision is not None:
        command += ["--save", revision]
    code = cli.main(command)
    output = capsys.readouterr()
    assert output.err == ""
    return code, json.loads(output.out)


def test_preview_is_read_only_and_save_preserves_routing(project, capsys, monkeypatch) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("model pin operation tried to spawn a process or use a network client")

    monkeypatch.setattr("subprocess.Popen", unexpected)
    monkeypatch.setattr("urllib.request.urlopen", unexpected)
    original = project.read_bytes()
    files = set(project.parent.iterdir())

    code, preview = _run(project, capsys)
    assert code == 0 and preview["status"] == "PREVIEW"
    assert preview["old_model_id"] == "old-model" and preview["new_model_id"] == "new-model"
    assert preview["model_status"] == "OPERATOR_SPECIFIED_UNVERIFIED"
    assert project.read_bytes() == original and set(project.parent.iterdir()) == files

    code, receipt = _run(project, capsys, revision=preview["revision"])
    assert code == 0 and receipt["status"] == "SAVED"
    assert receipt["old_model_id"] == "old-model" and receipt["new_model_id"] == "new-model"
    expected = json.loads(original)
    expected["providers"]["codex"]["review_command"] = "codex exec --model=new-model"
    assert json.loads(project.read_bytes()) == expected
    assert project.with_suffix(".json.bak").read_bytes() == original

    config = load_config(project.parent.parent, detect_remote=False)
    codex = next(adapter for adapter in adapters_from_config(config, unattended=True) if adapter.name == "codex")
    review, _ = _command_and_input(codex.command_for("review"), "synthetic review", structured_review=True)
    assert pinned_model(review) == "new-model"
    assert pinned_model(codex.command_for("code")) == "default-model"


def test_save_refuses_different_proposal_or_changed_config(project, capsys) -> None:
    code, preview = _run(project, capsys)
    assert code == 0
    revision = preview["revision"]
    assert _run(project, capsys, "different-model", revision=revision) == (2, {"status": "CONFIG_CONFLICT"})
    data = json.loads(project.read_bytes())
    data["other"]["value"] = "newer edit"
    project.write_text(json.dumps(data), encoding="utf-8")
    assert _run(project, capsys, revision=revision) == (2, {"status": "CONFIG_CONFLICT"})
    assert json.loads(project.read_bytes()) == data
    assert not project.with_suffix(".json.bak").exists()


def test_save_updates_implementation_override_without_changing_review(project, capsys) -> None:
    data = json.loads(project.read_bytes())
    data["providers"]["codex"]["implement_command"] = "codex exec --ephemeral -m old-implement --json"
    data["routing"]["pools"]["IMPLEMENT"] = ["codex"]
    data["routing"]["pools"]["REVIEW"] = ["claude"]
    project.write_text(json.dumps(data), encoding="utf-8")
    code, preview = _run(project, capsys, stage="IMPLEMENT")
    assert code == 0 and preview["old_model_id"] == "old-implement"
    assert _run(project, capsys, stage="IMPLEMENT", revision=preview["revision"])[0] == 0
    data["providers"]["codex"]["implement_command"] = "codex exec --ephemeral -m new-model --json"
    assert json.loads(project.read_bytes()) == data


def test_confirming_same_model_does_not_rewrite_config(project, capsys) -> None:
    original = project.read_bytes()
    code, preview = _run(project, capsys, "old-model")
    assert code == 0
    assert _run(project, capsys, "old-model") == (0, preview)
    code, receipt = _run(project, capsys, "old-model", revision=preview["revision"])
    assert code == 0 and receipt["status"] == "UNCHANGED"
    assert project.read_bytes() == original and not project.with_suffix(".json.bak").exists()


def test_byte_identical_config_replacement_invalidates_preview(project, capsys) -> None:
    original = project.read_bytes()
    code, preview = _run(project, capsys)
    assert code == 0
    other = project.with_name("intermediate.json")
    restored = project.with_name("restored.json")
    other.write_text('{"other": "concurrent config"}', encoding="utf-8")
    restored.write_bytes(original)
    mode = stat.S_IMODE(project.stat().st_mode)
    other.chmod(mode)
    restored.chmod(mode)
    other.replace(project)
    restored.replace(project)

    assert _run(project, capsys, revision=preview["revision"]) == (2, {"status": "CONFIG_CONFLICT"})
    assert project.read_bytes() == original and not project.with_suffix(".json.bak").exists()
    code, fresh = _run(project, capsys)
    assert code == 0 and fresh["revision"] != preview["revision"]
    assert _run(project, capsys, revision=fresh["revision"])[1]["status"] == "SAVED"


@pytest.mark.parametrize("change", ["path", "bytes"])
def test_changed_codex_executable_invalidates_preview(project, capsys, monkeypatch, change: str) -> None:
    original = project.read_bytes()
    code, preview = _run(project, capsys)
    assert code == 0
    if change == "path":
        tools = _stub_codex(project.parents[2] / "new-tools", b"inert Codex fixture")
        monkeypatch.setenv("PATH", str(tools.parent))
    else:
        executable = Path(os.environ["PATH"]) / ("codex.exe" if os.name == "nt" else "codex")
        executable.write_bytes(b"changed, still inert Codex fixture")

    assert _run(project, capsys, revision=preview["revision"]) == (2, {"status": "CONFIG_CONFLICT"})
    assert project.read_bytes() == original and not project.with_suffix(".json.bak").exists()
    code, fresh = _run(project, capsys)
    assert code == 0 and fresh["revision"] != preview["revision"]
    assert _run(project, capsys, revision=fresh["revision"])[1]["status"] == "SAVED"


def test_executable_change_during_save_aborts_publication(project, capsys, monkeypatch) -> None:
    original = project.read_bytes()
    code, preview = _run(project, capsys)
    assert code == 0
    other = _stub_codex(project.parents[2] / "new-tools", b"inert Codex fixture")
    write_backup = config_edit._write_backup

    def swap_path_after_backup(path: Path, content: bytes) -> Path:
        backup = write_backup(path, content)
        monkeypatch.setenv("PATH", str(other.parent))
        return backup

    monkeypatch.setattr(config_edit, "_write_backup", swap_path_after_backup)
    assert _run(project, capsys, revision=preview["revision"]) == (2, {"status": "CONFIG_CONFLICT"})
    assert project.read_bytes() == original and not project.with_suffix(".json.bak").exists()


def test_executable_change_after_final_config_check_aborts_publication(project, capsys, monkeypatch) -> None:
    original = project.read_bytes()
    code, preview = _run(project, capsys)
    assert code == 0
    prior_backup = project.with_suffix(".json.bak")
    prior_backup.write_bytes(b"previous backup")
    executable = Path(os.environ["PATH"]) / ("codex.exe" if os.name == "nt" else "codex")
    check_original = config_edit._ConfigEdit._check_original
    checks = 0

    def replace_executable_after_config_check(edit) -> None:
        nonlocal checks
        check_original(edit)
        checks += 1
        if checks == 2:
            executable.write_bytes(b"changed after the final config comparison")

    monkeypatch.setattr(config_edit._ConfigEdit, "_check_original", replace_executable_after_config_check)
    assert _run(project, capsys, revision=preview["revision"]) == (2, {"status": "CONFIG_CONFLICT"})
    assert checks == 2
    assert project.read_bytes() == original and prior_backup.read_bytes() == b"previous backup"
    assert {path.name for path in project.parent.iterdir()} == {"config.json", "config.json.bak", ".config.json.lock"}


@pytest.mark.parametrize("change", ("executable", "replacement", "resolution", "interpreter"))
def test_stage_identity_drift_at_config_publication_refuses_save(project, capsys, monkeypatch, change) -> None:
    executable = Path(os.environ["PATH"]) / ("codex.exe" if os.name == "nt" else "codex")
    affected = executable
    if change == "interpreter":
        if sys.platform != "linux":
            pytest.skip("direct script interpreter identity is checked on Linux")
        affected = executable.with_name("codex-interpreter")
        affected.write_bytes(b"inert interpreter fixture")
        affected.chmod(0o755)
        executable.write_text(f"#!{affected}\n# inert Codex fixture\n", encoding="utf-8")
    if change == "resolution":
        replacement = _stub_codex(project.parents[2] / "replacement", b"replacement Codex")
    if change == "replacement":
        replacement = executable.with_name("byte-identical-codex")
        replacement.write_bytes(executable.read_bytes())
        replacement.chmod(0o755)
    original = project.read_bytes()
    code, preview = _run(project, capsys)
    assert code == 0
    previous_backup = project.with_suffix(".json.bak")
    previous_backup.write_bytes(b"previous backup")
    check_original_identity = config_edit._ConfigEdit._check_original_identity

    def drift_after_final_config_identity(edit) -> None:
        check_original_identity(edit)
        if change == "resolution":
            monkeypatch.setenv("PATH", str(replacement.parent))
        elif change == "replacement":
            replacement.replace(executable)
        else:
            affected.write_bytes(b"changed identity at publication boundary")

    monkeypatch.setattr(config_edit._ConfigEdit, "_check_original_identity", drift_after_final_config_identity)
    assert _run(project, capsys, revision=preview["revision"]) == (2, {"status": "CONFIG_CONFLICT"})
    assert project.read_bytes() == original
    assert previous_backup.read_bytes() == b"previous backup"
    assert {path.name for path in project.parent.iterdir()} == {"config.json", "config.json.bak", ".config.json.lock"}


@pytest.mark.skipif(sys.platform != "linux", reason="Linux executable and interpreter identity")
def test_preview_refuses_executable_fifo_without_opening_it(project, capsys, monkeypatch) -> None:
    executable = Path(os.environ["PATH"]) / "codex"
    executable.unlink()
    os.mkfifo(executable, 0o755)

    def unexpected(_path):
        pytest.fail("a non-regular executable must not be opened")

    monkeypatch.setattr(provider_model_pin, "_linux_direct_script_interpreter", unexpected)
    assert _run(project, capsys) == (2, {"status": "EXECUTABLE_IDENTITY_UNVERIFIED"})


def test_config_revocation_during_final_stage_identity_check_is_preserved(project, capsys, monkeypatch) -> None:
    code, preview = _run(project, capsys)
    assert code == 0
    revoked = json.loads(project.read_bytes())
    revoked["authorization"]["unattended_providers"].remove("codex")
    replacement = project.with_name("external-edit.json")
    revoked_bytes = json.dumps(revoked).encode()
    replacement.write_bytes(revoked_bytes)
    verify_config = config_edit._ConfigEdit._check_original_identity
    command_files = provider_model_pin._command_files
    final = False

    def mark_final(edit) -> None:
        nonlocal final
        verify_config(edit)
        final = True

    def revoke_during_guard(command):
        if final:
            replacement.replace(project)
        return command_files(command)

    monkeypatch.setattr(config_edit._ConfigEdit, "_check_original_identity", mark_final)
    monkeypatch.setattr(provider_model_pin, "_command_files", revoke_during_guard)
    assert _run(project, capsys, revision=preview["revision"]) == (2, {"status": "CONFIG_CONFLICT"})
    assert project.read_bytes() == revoked_bytes


@pytest.mark.parametrize("atomic", [False, True])
def test_authorization_revocation_during_final_fingerprint_is_preserved(project, capsys, monkeypatch, atomic) -> None:
    code, preview = _run(project, capsys)
    assert code == 0
    removed = json.loads(project.read_bytes())
    removed["authorization"]["unattended_providers"].remove("codex")
    revoked_bytes = json.dumps(removed).encode()
    prior_backup = project.with_suffix(".json.bak")
    prior_backup.write_bytes(b"previous backup")
    check_original = config_edit._ConfigEdit._check_original
    fingerprint = provider_model_pin.provider_command_fingerprint
    checks = 0
    revoked = False

    def count_config_checks(edit) -> None:
        nonlocal checks
        check_original(edit)
        checks += 1

    def revoke_while_fingerprinting(*args, **kwargs):
        nonlocal revoked
        if checks == 2 and not revoked:
            if atomic:
                replacement = project.with_name("external-edit.json")
                replacement.write_bytes(revoked_bytes)
                replacement.replace(project)
            else:
                project.write_bytes(revoked_bytes)
            revoked = True
        return fingerprint(*args, **kwargs)

    monkeypatch.setattr(config_edit._ConfigEdit, "_check_original", count_config_checks)
    monkeypatch.setattr(provider_model_pin, "provider_command_fingerprint", revoke_while_fingerprinting)
    assert _run(project, capsys, revision=preview["revision"]) == (2, {"status": "CONFIG_CONFLICT"})
    assert revoked and checks == 2
    assert project.read_bytes() == revoked_bytes and prior_backup.read_bytes() == b"previous backup"
    assert {path.name for path in project.parent.iterdir()} == {"config.json", "config.json.bak", ".config.json.lock"}


@pytest.mark.parametrize("available", [False, True])
def test_explicit_codex_path_cannot_substitute_path_installation(project, capsys, monkeypatch, available: bool) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("model pin operation spawned a process")

    monkeypatch.setattr("subprocess.Popen", unexpected)
    directory = project.parents[2] / "explicit codex"
    config = json.loads(project.read_bytes())
    executable = (
        _stub_codex(directory, b"explicit inert executable")
        if available else directory / ("codex.exe" if os.name == "nt" else "codex")
    )
    config["providers"]["codex"]["review_command"] = shlex.join((str(executable), "exec", "--model", "old-model"))
    project.write_text(json.dumps(config), encoding="utf-8")
    original = project.read_bytes()

    code, preview = _run(project, capsys)
    if available:
        assert code == 0 and preview["status"] == "PREVIEW"
        assert _run(project, capsys, revision=preview["revision"])[1]["status"] == "SAVED"
        saved = json.loads(project.read_bytes())["providers"]["codex"]["review_command"]
        assert shlex.split(saved) == [str(executable), "exec", "--model", "new-model"]
    else:
        assert (code, preview) == (2, {"status": "EXECUTABLE_IDENTITY_UNVERIFIED"})
        assert _run(project, capsys, revision="0" * 64) == (2, {"status": "EXECUTABLE_IDENTITY_UNVERIFIED"})
        assert project.read_bytes() == original and not project.with_suffix(".json.bak").exists()


@pytest.mark.parametrize("review_command,status", [
    (None, "STAGE_COMMAND_REQUIRED"),
    ("codex exec", "UNSUPPORTED_STAGE_COMMAND"),
    ("codex exec --model first -m second", "UNSUPPORTED_STAGE_COMMAND"),
    ("codex exec --model old-model -- --model injected", "UNSUPPORTED_STAGE_COMMAND"),
    ("codex exec --model sk-secret-example", "UNSUPPORTED_STAGE_COMMAND"),
    ("python wrapper.py --model old-model", "PROVIDER_NOT_AUTHORIZED"),
])
def test_preview_refuses_unverifiable_stage_commands(project, capsys, review_command, status) -> None:
    data = json.loads(project.read_bytes())
    data["providers"]["codex"]["review_command"] = review_command
    project.write_text(json.dumps(data), encoding="utf-8")
    before = project.read_bytes()
    assert _run(project, capsys) == (2, {"status": status})
    assert project.read_bytes() == before


def test_existing_authorization_is_required_and_model_errors_are_sanitized(project, capsys) -> None:
    assert _run(project, capsys, "sk-private-example") == (2, {"status": "INVALID_MODEL_ID"})
    assert _run(project, capsys, provider="claude") == (2, {"status": "UNSUPPORTED_PROVIDER"})
    data = json.loads(project.read_bytes())
    data["authorization"]["unattended_providers"].remove("codex")
    project.write_text(json.dumps(data), encoding="utf-8")
    assert _run(project, capsys) == (2, {"status": "PROVIDER_NOT_AUTHORIZED"})
