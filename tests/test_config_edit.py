from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from stagemesh import cli
from stagemesh.config import ConfigValidationError
from stagemesh.config_edit import ConfigConflictError, edit_config


@pytest.mark.parametrize("setting", ["providers", "queue"])
def test_bootstrap_config_writers_share_cli_lock(tmp_path: Path, monkeypatch, setting: str) -> None:
    path = tmp_path.resolve() / ".stagemesh" / "config.json"
    path.parent.mkdir()
    initial = {
        "providers": {"codex": "codex exec"},
        "task_sources": [{"name": "github", "type": "github", "labels": ["status:QUEUED"]}],
        "unrelated": {"retain": True},
    }
    path.write_text(json.dumps(initial), encoding="utf-8")
    script = Path(cli.__file__).resolve().parents[2] / "scripts" / "bootstrap_stagemesh.py"
    child = """
import runpy
import sys
from pathlib import Path

bootstrap = runpy.run_path(sys.argv[1])
configure = bootstrap['_configure_providers' if sys.argv[3] == 'providers' else '_configure_queue_source']
configure.__globals__['PROJECT'] = Path(sys.argv[2])
try:
    configure(['codex', 'claude']) if sys.argv[3] == 'providers' else configure()
except ValueError as exc:
    sys.exit(str(exc))
"""
    command = [sys.executable, "-I", "-S", "-c", child, str(script), str(tmp_path), setting]
    replace = os.replace
    contenders = []

    def overlap(source, target):
        assert target == path
        contenders.append(subprocess.run(command, capture_output=True, text=True, check=False, timeout=20))
        replace(source, target)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "replace", overlap)
        assert cli._write_provider_authorization(tmp_path, ("codex",)) == ("codex",)

    assert len(contenders) == 1
    assert contenders[0].returncode == 1 and "config is being updated" in contenders[0].stderr
    assert json.loads(path.read_bytes()) == {**initial, "authorization": {"unattended_providers": ["codex"]}}

    assert subprocess.run(command, capture_output=True, check=False, timeout=20).returncode == 0
    saved = json.loads(path.read_bytes())
    assert saved["authorization"] == {"unattended_providers": ["codex"]}
    assert saved["unrelated"] == {"retain": True}
    if setting == "providers":
        assert saved["routing"]["pools"]["IMPLEMENT"] == ["codex", "claude"]
        assert saved["providers"]["claude"]["command"] == "claude -p"
    else:
        assert saved["task_sources"][0]["labels"] == ["stagemesh:ready"]


def test_provider_profile_cannot_overwrite_concurrent_authorization(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path.resolve() / ".stagemesh" / "config.json"
    path.parent.mkdir()
    initial = {"providers": {"codex": "codex exec", "claude": "claude -p"}, "unrelated": {"retain": True}}
    path.write_text(json.dumps(initial), encoding="utf-8")
    command = [
        sys.executable, "-c", "from stagemesh.cli import main; raise SystemExit(main())",
        "--project", str(tmp_path), "provider-profile", "use", "balanced", "--json",
    ]
    env = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1])}
    replace = os.replace
    contenders = []

    def overlap(source, target):
        assert target == path
        contenders.append(subprocess.run(command, env=env, capture_output=True, text=True, check=False, timeout=20))
        replace(source, target)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "replace", overlap)
        assert cli._write_provider_authorization(tmp_path, ("codex",)) == ("codex",)

    assert len(contenders) == 1
    assert contenders[0].returncode == 2, contenders[0].stdout
    assert "config is being updated" in contenders[0].stderr
    assert json.loads(path.read_bytes()) == {**initial, "authorization": {"unattended_providers": ["codex"]}}

    assert subprocess.run(command, env=env, capture_output=True, check=False, timeout=20).returncode == 0
    saved = json.loads(path.read_bytes())
    assert saved["routing"]["provider_profile"] == "balanced"
    assert {key: value for key, value in saved.items() if key != "routing"} == {
        **initial, "authorization": {"unattended_providers": ["codex"]},
    }


def test_changed_bytes_after_validation_abort_config_write_and_backup(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text('{"settings": {"value": 1}}', encoding="utf-8")
    manual_change = b'{"settings": {"value": 3}}'

    def validate(candidate: Path) -> None:
        assert json.loads(candidate.read_bytes()) == {"settings": {"value": 2}}
        path.write_bytes(manual_change)

    with pytest.raises(ConfigConflictError, match="config changed during the edit"):
        with edit_config(path) as edit:
            edit.data["settings"] = {"value": 2}
            edit.write(validate=validate, backup=True)

    assert path.read_bytes() == manual_change
    assert {entry.name for entry in tmp_path.iterdir()} == {"config.json", ".config.json.lock"}
    with edit_config(path) as edit:
        assert edit.data == {"settings": {"value": 3}}


def test_interrupted_backup_never_publishes_incomplete_bytes(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "config.json"
    original = b'{ "preserved": true }\n'
    path.write_bytes(original)
    prior_backup = path.with_suffix(".json.bak")
    prior_backup.write_bytes(b"previous backup")
    fsync = os.fsync
    calls = 0

    def cancel_backup(descriptor):
        nonlocal calls
        calls += 1
        if calls == 2:
            assert not path.with_suffix(".json.bak.1").exists()
            raise KeyboardInterrupt
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", cancel_backup)
    with pytest.raises(KeyboardInterrupt), edit_config(path) as edit:
        edit.data["added"] = "new value"
        edit.write(backup=True)

    assert path.read_bytes() == original
    assert prior_backup.read_bytes() == b"previous backup"
    assert {entry.name for entry in tmp_path.iterdir()} == {"config.json", "config.json.bak", ".config.json.lock"}


def test_migration_preview_and_write_accept_same_bom_config(tmp_path: Path, capsys) -> None:
    path = tmp_path / ".stagemesh" / "config.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps({"providers": {"claude": "claude -p", "claude-review": "claude -p --permission-mode plan"}}),
        encoding="utf-8-sig",
    )
    original = path.read_bytes()
    command = ["--project", str(tmp_path), "config", "migrate", "--json"]

    assert cli.main(command) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["dry_run"] and preview["changed"]
    assert path.read_bytes() == original and list(path.parent.iterdir()) == [path]

    assert cli.main([*command, "--write"]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["data"] == preview["data"] == json.loads(path.read_bytes())
    assert Path(saved["backup_path"]).read_bytes() == original


@pytest.mark.skipif(os.name == "nt", reason="POSIX config file mode bits")
def test_config_commit_preserves_mode_and_copies_exact_backup(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    original = b'{ "preserved": true }\n'
    path.write_bytes(original)
    path.chmod(0o640)
    prior_backup = path.with_suffix(".json.bak")
    prior_backup.write_bytes(b"previous backup")

    with edit_config(path) as edit:
        edit.data["added"] = "new value"
        changed, backup = edit.write(backup=True)

    assert changed and backup == path.with_suffix(".json.bak.1")
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert backup.read_bytes() == original and prior_backup.read_bytes() == b"previous backup"
    assert json.loads(path.read_bytes()) == {"preserved": True, "added": "new value"}


@pytest.mark.parametrize("linked_part", ["config", "lock", "directory", "hardlink"])
def test_config_edit_refuses_linked_paths(tmp_path: Path, linked_part: str) -> None:
    target = tmp_path / "untouched"
    target.mkdir()
    target_file = target / "config.json"
    target_file.write_bytes(b"{}")
    runtime = tmp_path / ".stagemesh"
    try:
        if linked_part == "directory":
            runtime.symlink_to(target, target_is_directory=True)
        else:
            runtime.mkdir()
            name = "config.json" if linked_part == "config" else ".config.json.lock"
            if linked_part == "hardlink":
                (runtime / "config.json").hardlink_to(target_file)
            else:
                (runtime / name).symlink_to(target_file)
    except OSError as exc:
        pytest.skip(f"filesystem links unavailable: {exc}")

    with pytest.raises(ConfigValidationError, match="without links"):
        with edit_config(runtime / "config.json"):
            pytest.fail("linked config path was accepted")
    assert list(target.iterdir()) == [target_file]
    assert target_file.read_bytes() == b"{}"
