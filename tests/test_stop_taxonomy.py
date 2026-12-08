from __future__ import annotations

import re
from pathlib import Path

import pytest

from stagemesh.stop_taxonomy import ENGINEER, OWNER, PROVIDER, SYSTEM, classify_stop
from stagemesh.survivor_wave import TaskRecord


@pytest.mark.parametrize(
    ("reason", "owner", "auto"),
    [
        ("REFUSED:provider_qualification", SYSTEM, True),
        ("MAX_STEPS", SYSTEM, True),
        ("WAITING_FOR_CAPACITY", SYSTEM, True),
        ("REFUSED:approval_missing", OWNER, False),
        ("REFUSED:planning_gate", OWNER, False),
        ("RUNNER_CRASH", ENGINEER, False),
        ("REFUSED:something_new", ENGINEER, False),
        (None, ENGINEER, False),
    ],
)
def test_stop_owner_and_recovery(reason, owner, auto) -> None:
    stop = classify_stop(reason)
    assert (stop.owner, stop.auto_recoverable) == (owner, auto)
    assert stop.action


def test_provider_causes_are_found_in_the_message() -> None:
    assert classify_stop("BLOCKED_X", "failed: authentication_failure").owner == PROVIDER
    assert classify_stop("X", "quota_rate_limit hit").auto_recoverable is True


def test_every_refusal_literal_the_runner_emits_is_classified() -> None:
    """A new REFUSED:<code> in the run path must be added to the taxonomy, or this test names it."""
    source = Path(__file__).resolve().parents[1] / "src" / "stagemesh"
    literals: set[str] = set()
    for name in ("survivor_wave.py", "run_window.py", "stage_dispatch.py", "cli.py", "run_ready.py"):
        literals |= set(re.findall(r'"(REFUSED:[a-z_]+)"', (source / name).read_text(encoding="utf-8")))
    unclassified = sorted(code for code in literals if classify_stop(code).action.startswith("unclassified"))
    assert unclassified == [], f"add to stop_taxonomy: {unclassified}"


def test_task_record_reports_the_stop_owner_only_for_stopped_tasks() -> None:
    stopped = TaskRecord(task_id="1", stop_reason="REFUSED:provider_qualification", outcome="open").to_dict()
    assert stopped["stop"]["owner"] == SYSTEM and stopped["stop"]["auto_recoverable"] is True
    assert "stop" not in TaskRecord(task_id="2", stop_reason="DONE", outcome="done").to_dict()


def test_continue_json_reports_a_typed_target_selection_refusal(tmp_path: Path, monkeypatch, capsys) -> None:
    import argparse
    import json
    import sys

    import stagemesh.cli as cli_module
    from stagemesh.coordinator import Coordinator, TargetSelectionError
    from stagemesh.git import GitWorkspace

    project = tmp_path / "proj"
    project.mkdir()
    git = GitWorkspace(project)
    git.init_if_needed()
    (project / "a.txt").write_text("a\n", encoding="utf-8")
    git.commit_all("base")
    runtime = project / ".stagemesh"
    runtime.mkdir()
    (runtime / "backlog.json").write_text(json.dumps({"tasks": [{"id": "t1", "title": "t"}]}), encoding="utf-8")
    first, second = tmp_path / "first.py", tmp_path / "second.py"
    first.write_text("pass\n", encoding="utf-8")
    second.write_text("pass\n", encoding="utf-8")
    (runtime / "config.json").write_text(json.dumps({
        "routing": {"mode": "STAGED", "pools": {"IMPLEMENT": ["codex"], "REVIEW": ["claude"]}},
        "providers": {"codex": f'"{sys.executable}" "{first}"', "claude": f'"{sys.executable}" "{second}"'},
    }), encoding="utf-8")

    def refuse(self):
        raise TargetSelectionError("no such task")

    monkeypatch.setattr(Coordinator, "tick", refuse)
    args = argparse.Namespace(project=str(project), once=True, json=True, provider=None, dry_run=False, task="t1")

    assert cli_module.command_continue(args) == 2
    envelope = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert envelope["stop_reason"] == "REFUSED:target_selection" and "no such task" in envelope["message"]
