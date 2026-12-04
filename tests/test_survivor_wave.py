"""Survivor wave orchestration. No provider, git remote or gh is used: the task runner, baseline advancer and PR opener are fakes."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest
from test_run_ready import _project

import stagemesh.cli as cli_module
from stagemesh.audit import record_audit
from stagemesh.block_kinds import BlockKind, record_block
from stagemesh.domain import EvidenceKind, EvidenceStatus, ExecutionKind, Stage
from stagemesh.persistence import Store
from stagemesh.survivor_wave import (
    ORPHAN_EVENT,
    RunResult,
    WaveHooks,
    format_report,
    infrastructure_signature,
    parse_task_ids,
    run_wave,
    select_eligible,
    should_advance_baseline,
)

OLD, NEW = "a" * 40, "b" * 40


def make_store(tmp_path: Path, ids: list[str], *, publication: bool = False) -> tuple[Store, Path]:
    config = {"github": {"owner": "fixture", "repo": "repo"}} if publication else None
    project = _project(tmp_path, ids, config=config)
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    cli_module._sync_all_sources(store, project, cli_module.load_config(project), None)
    for task_id in ids:
        store.set_task_baseline(task_id, OLD)
        path = project / ".stagemesh/contracts" / f"{task_id}.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["allowed_files"] = [f"docs/{task_id}.md"]
        path.write_text(json.dumps(payload), encoding="utf-8")
    return store, project


class Rig:
    """Fake hooks. `behaviour[task]` is called in the worker thread with its own store connection, like a real child process would."""

    def __init__(self, project: Path, behaviour: dict[str, object] | None = None, *, ancestors: bool = True, target: str | None = NEW):
        self.project = project
        self.behaviour = behaviour or {}
        self.advanced: list[str] = []
        self.runs: list[str] = []
        self.prs: list[str] = []
        self.lock = threading.Lock()
        self.ancestors = ancestors
        self.target = target

    def worker_store(self) -> Store:
        store = Store(self.project / ".stagemesh" / "stagemesh.sqlite3")
        store.migrate()
        return store

    def run_task(self, task_id: str, max_steps: int) -> RunResult:
        with self.lock:
            self.runs.append(task_id)
        action = self.behaviour.get(task_id)
        if action is None:
            return self.finish_done(task_id)
        return action(self, task_id) if callable(action) else action

    def finish_done(self, task_id: str, *, review_failed_first: bool = False, sha: str | None = None) -> RunResult:
        store = self.worker_store()
        try:
            sha = sha or (task_id.replace("-", "") + "1" * 40)[:40]
            store.add_candidate(task_id, sha, "codex", True)
            store.add_evidence(task_id, sha, EvidenceKind.VALIDATION, EvidenceStatus.PASSED)
            if review_failed_first:  # a product finding: the normal loop remediates it inside the same run
                store.add_evidence(task_id, sha, EvidenceKind.REVIEW, EvidenceStatus.FAILED)
            store.add_evidence(task_id, sha, EvidenceKind.REVIEW, EvidenceStatus.PASSED)
            store.add_evidence(task_id, sha, EvidenceKind.INTEGRATION, EvidenceStatus.PASSED)
            store.advance_task(task_id, Stage.DONE)
        finally:
            store.close()
        return RunResult("DONE")

    def advance(self, task_id: str) -> dict:
        self.advanced.append(task_id)
        return {"new_baseline": NEW}

    def open_pr(self, record) -> str:
        self.prs.append(record.task_id)
        return f"https://example.invalid/pr/{record.task_id}"

    def hooks(self) -> WaveHooks:
        return WaveHooks(
            run_task=self.run_task,
            advance_baseline=self.advance,
            open_pr=self.open_pr,
            target_sha=lambda: self.target,
            is_ancestor=lambda older, newer: self.ancestors,
        )


def test_finished_batch_defers_publication_after_deadline(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["1"])
    now = [0.0]
    def work(rig, task_id):
        result = rig.finish_done(task_id)
        now[0] = 11.0
        return result
    rig = Rig(project, {"1": work})
    report = run_wave(store, ["1"], rig.hooks(), deadline=10.0, clock=lambda: now[0])
    assert report.time_limit_reached and not rig.prs
    assert report.tasks[0].resumable and report.tasks[0].stop_reason == "PR_DELIVERY_PENDING"
    assert report.tasks[0].landing == "staged_not_published"
    assert store.get_task("1")["stage"] == "INTEGRATE"
    assert report.tasks[0].validation == report.tasks[0].review == "PASSED"


def test_publication_commands_are_bounded_and_stop_at_deadline(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    from stagemesh import survivor_wave

    now = [100.0]
    sha = "a" * 40
    calls = []
    def execute(argv, **kwargs):
        calls.append((argv, kwargs["timeout"]))
        output = sha
        if argv[0] == "gh":
            output = json.dumps([_hosted_publication(sha, "main")])
        return subprocess.CompletedProcess(argv, 0, output, "")
    monkeypatch.setattr(survivor_wave.subprocess, "run", execute)
    opener = survivor_wave.git_gh_pr_opener(tmp_path, clock=lambda: now[0])
    opener.set_deadline(105.0)
    record = survivor_wave.TaskRecord("1", integrated_candidate=sha)
    assert opener(record) == "https://github.com/fixture/repo/pull/1"
    assert calls and all(0 < timeout <= 5 for _, timeout in calls)
    before = len(calls)
    now[0] = 106.0
    with pytest.raises(RuntimeError, match="deadline"):
        opener(record)
    assert len(calls) == before


def test_the_wave_selects_only_eligible_tasks_and_says_why_it_skips_the_rest(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1", "T-2", "T-3"])
    store.advance_task("T-2", Stage.DONE)
    store.start_execution(task_id="T-3", claim_id=None, kind=ExecutionKind.VALIDATION)

    eligible, skipped = select_eligible(store, ["T-1", "T-2", "T-3", "T-9"])

    assert eligible == ["T-1"]
    assert skipped == {"T-2": "already done", "T-3": "has an active claim or running execution", "T-9": "no such task"}
    rig = Rig(project)
    report = run_wave(store, ["T-1", "T-2", "T-3", "T-9"], rig.hooks(), concurrency=2)
    assert rig.runs == ["T-1"]
    assert {t.task_id: t.outcome for t in report.tasks} == {"T-1": "done", "T-2": "skipped", "T-3": "skipped", "T-9": "skipped"}


def test_stale_baseline_is_advanced_only_when_that_cannot_discard_progress(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1", "T-2", "T-3", "T-4"])
    store.rebaseline_task("T-3", NEW)  # already current
    store.add_candidate("T-2", "c" * 40, "codex", True)
    store.add_evidence("T-2", "c" * 40, EvidenceKind.VALIDATION, EvidenceStatus.PASSED)  # validated work worth keeping
    rig = Rig(project)
    hooks = rig.hooks()

    assert should_advance_baseline(store, "T-1", hooks) is True
    assert should_advance_baseline(store, "T-2", hooks) is False  # integration refreshes a validated candidate by itself
    assert should_advance_baseline(store, "T-3", hooks) is False
    rig.ancestors = False
    assert should_advance_baseline(store, "T-4", hooks) is False  # not an ancestor of the target: never moved sideways
    rig.ancestors, rig.target = True, None
    assert should_advance_baseline(store, "T-4", hooks) is False

    rig.target = NEW
    report = run_wave(store, ["T-1", "T-2", "T-3"], hooks, concurrency=1, open_prs=False)
    assert rig.advanced == ["T-1"]
    assert {t.task_id: t.baseline_advanced for t in report.tasks} == {"T-1": True, "T-2": False, "T-3": False}

    store2, project2 = make_store(tmp_path / "off", ["T-1"])
    rig2 = Rig(project2)
    off = run_wave(store2, ["T-1"], rig2.hooks(), advance_baselines=False, open_prs=False)
    assert rig2.advanced == [] and off.tasks[0].baseline_advanced is False


def test_a_completed_task_gets_a_pr_request_but_nothing_is_merged(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1", "T-2"])
    rig = Rig(project, {"T-2": RunResult("MAX_STEPS", "stopped after 3 steps")})

    report = run_wave(store, ["T-1", "T-2"], rig.hooks(), concurrency=2)

    by_id = {t.task_id: t for t in report.tasks}
    assert by_id["T-1"].outcome == "done" and by_id["T-1"].pr_url == "https://example.invalid/pr/T-1"
    assert by_id["T-2"].outcome == "open" and by_id["T-2"].pr_url is None  # unfinished: no PR
    assert rig.prs == ["T-1"]
    assert not any("merge" in name for name in WaveHooks.__dataclass_fields__)  # the wave has no way to merge

    no_pr = run_wave(store, ["T-2"], rig.hooks(), open_prs=False)
    assert rig.prs == ["T-1"] and no_pr.tasks[0].pr_url is None


def test_a_pr_failure_is_reported_and_preserves_the_verified_candidate(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1"])
    rig = Rig(project)
    hooks = rig.hooks()
    hooks.open_pr = lambda record: (_ for _ in ()).throw(RuntimeError("gh is not installed"))

    report = run_wave(store, ["T-1"], hooks)

    task = report.tasks[0]
    assert task.outcome == "open" and task.pr_url is None and task.resumable
    assert "gh is not installed" in task.pr_error and not report.ok
    assert task.validation == task.review == task.integration == "PASSED"
    assert task.integrated_candidate == store.latest_candidate("T-1")["sha"]
    assert (task.final_stage, task.final_status) == ("INTEGRATE", "OPEN")


def test_the_same_infrastructure_failure_on_two_tasks_stops_the_wave(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1", "T-2", "T-3", "T-4"])
    fail = RunResult("CURRENT_PROBLEM", "health has current problems: stale_running_executions")
    rig = Rig(project, {"T-1": fail, "T-2": fail})

    report = run_wave(store, ["T-1", "T-2", "T-3", "T-4"], rig.hooks(), concurrency=1)

    assert report.stopped_early and "shared infrastructure failure on tasks T-1, T-2" in report.stop_reason
    assert rig.runs == ["T-1", "T-2"]  # nothing else was started
    assert {t.task_id: t.outcome for t in report.tasks} == {
        "T-1": "infrastructure_failure",
        "T-2": "infrastructure_failure",
        "T-3": "not_started",
        "T-4": "not_started",
    }
    assert report.ok is False


def test_different_infrastructure_failures_do_not_stop_the_wave(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1", "T-2", "T-3"])
    rig = Rig(project, {"T-1": RunResult("CURRENT_PROBLEM", "blocked_tasks"), "T-2": RunResult("TARGET_ERROR", "no such target")})

    report = run_wave(store, ["T-1", "T-2", "T-3"], rig.hooks(), concurrency=1)

    assert report.stopped_early is False and rig.runs == ["T-1", "T-2", "T-3"]
    assert report.ok is False
    assert infrastructure_signature(RunResult("DONE")) is None and infrastructure_signature(RunResult("BLOCKED", "review failed")) is None


def test_a_product_review_failure_is_remediated_inside_the_run_and_is_not_a_wave_failure(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1", "T-2"])
    rig = Rig(project, {"T-1": lambda rig, task: rig.finish_done(task, review_failed_first=True)})

    report = run_wave(store, ["T-1", "T-2"], rig.hooks(), concurrency=2)

    assert report.ok and not report.stopped_early
    assert {t.task_id: t.outcome for t in report.tasks} == {"T-1": "done", "T-2": "done"}
    assert report.tasks[0].review == "PASSED"  # the failed review is history; the final one passed


def test_a_design_blocker_marks_only_that_task_and_the_wave_carries_on(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1", "T-2", "T-3"])

    def design_block(rig: Rig, task_id: str) -> RunResult:
        worker = rig.worker_store()
        try:
            sha = "d" * 40
            worker.add_candidate(task_id, sha, "codex", True)
            worker.add_evidence(task_id, sha, EvidenceKind.VALIDATION, EvidenceStatus.PASSED)
            worker.add_evidence(task_id, sha, EvidenceKind.REVIEW, EvidenceStatus.FAILED)
            worker.upsert_finding("f1", task_id, sha, "error", "unproven providers are eligible by default")
            record_block(worker, task_id, BlockKind.HUMAN_DECISION, "Should unproven providers be eligible by default?")
        finally:
            worker.close()
        return RunResult("BLOCKED", "task exhausted its remediation budget")

    rig = Rig(project, {"T-2": design_block})

    report = run_wave(store, ["T-1", "T-2", "T-3"], rig.hooks(), concurrency=1)

    by_id = {t.task_id: t for t in report.tasks}
    assert by_id["T-2"].outcome == "blocked_needs_decision" and by_id["T-2"].final_status == "BLOCKED"
    assert by_id["T-2"].reason == "Should unproven providers be eligible by default?"  # the concrete question, not a budget message
    assert by_id["T-1"].outcome == by_id["T-3"].outcome == "done"  # others are unaffected
    assert report.ok and rig.runs == ["T-1", "T-2", "T-3"]

    store2, project2 = make_store(tmp_path / "again", ["T-1", "T-2", "T-3"])
    rig2 = Rig(project2, {"T-1": design_block})
    stopped = run_wave(store2, ["T-1", "T-2", "T-3"], rig2.hooks(), concurrency=1, stop_on_blocked=True)
    assert stopped.stopped_early and rig2.runs == ["T-1"]  # policy: stop on the first blocked task


def test_an_orphan_event_increase_stops_the_wave_and_fails_it(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1", "T-2", "T-3"])

    def leak_an_orphan(rig: Rig, task_id: str) -> RunResult:
        worker = rig.worker_store()
        try:
            record_audit(worker, ORPHAN_EVENT, {"task_id": "T-2", "reason": "ORPHANED_BUILTIN_STAGE_EXECUTION"})
        finally:
            worker.close()
        return rig.finish_done(task_id)

    rig = Rig(project, {"T-1": leak_an_orphan})

    report = run_wave(store, ["T-1", "T-2", "T-3"], rig.hooks(), concurrency=1)

    assert report.stopped_early and "orphan" in report.stop_reason
    assert (report.orphan_events_before, report.orphan_events_after) == (0, 1)
    assert report.ok is False and rig.runs == ["T-1"]
    assert report.tasks[1].outcome == "not_started" and report.tasks[2].outcome == "not_started"


def test_the_concurrency_limit_is_respected(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1", "T-2", "T-3", "T-4"])
    state = {"now": 0, "peak": 0}

    def slow(rig: Rig, task_id: str) -> RunResult:
        with rig.lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.15)
        with rig.lock:
            state["now"] -= 1
        return rig.finish_done(task_id)

    rig = Rig(project, {t: slow for t in ("T-1", "T-2", "T-3", "T-4")})

    report = run_wave(store, ["T-1", "T-2", "T-3", "T-4"], rig.hooks(), concurrency=2, open_prs=False)

    assert state["peak"] == 2 and all(t.outcome == "done" for t in report.tasks)


def test_the_report_has_per_task_status_baselines_candidates_and_pr_urls(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1", "T-2"])
    rig = Rig(project, {"T-2": RunResult("MAX_STEPS", "stopped after 2 steps")})

    report = run_wave(store, ["T-1", "T-2"], rig.hooks(), concurrency=2)

    text = format_report(report)
    assert "survivor wave: OK" in text and "orphan-recovery events: 0 -> 0" in text
    assert "T-1: done -> PR opened, ready for merge (OPEN) (DONE/DONE)" in text and "T-2: open" in text
    assert "PR: https://example.invalid/pr/T-1" in text
    assert text.count("baseline aaaaaaa") == 2  # before; the fake advancer does not rewrite the ledger
    data = json.loads(json.dumps(report.to_dict()))
    first = next(t for t in data["tasks"] if t["task_id"] == "T-1")
    assert first["pr_url"] and first["validation"] == "PASSED" and first["review"] == "PASSED" and first["integration"] == "PASSED"
    assert first["baseline_before"] == OLD and first["candidates"] and first["final_status"] == "DONE"
    assert data["ok"] is True and data["orphan_events_before"] == data["orphan_events_after"] == 0


def test_cli_surface_has_the_wave_flags_and_no_merge_option() -> None:
    parser = cli_module.build_parser()

    args = parser.parse_args(["survivor-wave", "--tasks", "155,156,159", "--concurrency", "2", "--max-steps-per-task", "9"])

    assert (args.tasks, args.concurrency, args.max_steps_per_task) == ("155,156,159", 2, 9)
    assert args.no_pr is False and args.no_advance_baselines is False and args.stop_on_blocked is False
    assert parse_task_ids("155, 156,155 159") == ["155", "156", "159"]
    with pytest.raises(SystemExit):
        parser.parse_args(["survivor-wave", "--tasks", "1", "--merge"])  # the wave never merges


def test_subprocess_runner_maps_continue_output_to_a_run_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    from stagemesh import survivor_wave

    outputs = iter(
        [
            sp.CompletedProcess([], 0, json.dumps({"stop_reason": "DONE", "message": ""}), ""),
            sp.CompletedProcess([], 2, json.dumps({"refused": True, "code": "current_problems", "message": "health has current problems"}), ""),
            sp.CompletedProcess([], 1, "Traceback (most recent call last): boom", ""),
            sp.CompletedProcess([], 2, json.dumps({"refused": True, "stop_reason": "REFUSED:selection_scope", "message": "scope changed"}), ""),
            sp.CompletedProcess([], 2, "[]", "expected an object"),
        ]
    )
    seen: list[list[str]] = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return next(outputs)

    monkeypatch.setattr(survivor_wave, "run_child_bounded", lambda argv, env, deadline, **_: fake_run(argv, env=env))
    run = survivor_wave.subprocess_task_runner(tmp_path)

    done, refused, crashed = run("155", 6), run("156", 6), run("159", 6)

    assert (done.stop_reason, done.exit_code) == ("DONE", 0)
    assert refused.stop_reason == "CURRENT_PROBLEMS" and "current problems" in refused.message
    assert crashed.stop_reason == "RUNNER_CRASH" and "boom" in crashed.message
    assert seen[0][-6:] == ["continue", "--task", "155", "--max-steps", "6", "--json"]
    assert "--dry-run" not in seen[0] and seen[1][-4] == "156" and seen[2][-4] == "159"
    assert infrastructure_signature(refused) == "message:health has current problems"
    assert infrastructure_signature(crashed).startswith("RUNNER_CRASH:")
    scope = run("160", 6)
    assert (scope.stop_reason, scope.message) == ("REFUSED:selection_scope", "scope changed")
    malformed = run("161", 6)
    assert (malformed.stop_reason, malformed.message) == ("RUNNER_CRASH", "expected an object")


@pytest.mark.parametrize("mode", [None, "skip_failed", "required"])
def test_child_runner_preserves_live_acceptance_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str | None) -> None:
    import subprocess as sp

    from stagemesh import survivor_wave

    seen = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return sp.CompletedProcess(argv, 0, json.dumps({"stop_reason": "DONE"}), "")

    monkeypatch.setattr(survivor_wave, "run_child_bounded", lambda argv, env, deadline, **_: fake_run(argv, env=env))
    runner = survivor_wave.subprocess_task_runner(tmp_path, live_acceptance=mode)
    assert runner("generic-task", 2).stop_reason == "DONE"
    child_args = cli_module.build_parser().parse_args(seen[0][3:])
    assert child_args.live_acceptance == mode


def test_window_child_carries_unattended_authorization_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    from stagemesh import survivor_wave
    from stagemesh.provider_authorization import UNATTENDED_ENV

    envs = []

    def fake_run(argv, **kwargs):
        envs.append(kwargs["env"])
        return sp.CompletedProcess(argv, 0, json.dumps({"stop_reason": "DONE"}), "")

    monkeypatch.delenv(UNATTENDED_ENV, raising=False)
    monkeypatch.setattr(survivor_wave, "run_child_bounded", lambda argv, env, deadline, **_: fake_run(argv, env=env))
    survivor_wave.subprocess_task_runner(tmp_path, unattended=True)("1", 1)
    survivor_wave.subprocess_task_runner(tmp_path)("1", 1)
    assert envs[0][UNATTENDED_ENV] == "1"
    assert UNATTENDED_ENV not in envs[1]


def test_child_runner_preserves_run_scoped_provider_subset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    from stagemesh import survivor_wave

    seen = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return sp.CompletedProcess(argv, 0, json.dumps({"stop_reason": "DONE"}), "")

    monkeypatch.setattr(survivor_wave, "run_child_bounded", lambda argv, env, deadline, **_: fake_run(argv, env=env))
    runner = survivor_wave.subprocess_task_runner(tmp_path, providers=("agy", "codex"))

    assert runner("generic-task", 2).stop_reason == "DONE"
    child_args = cli_module.build_parser().parse_args(seen[0][3:])
    assert child_args.providers == "agy,codex"


def test_survivor_wave_command_reports_skips_without_running_anything(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store, project = make_store(tmp_path, ["T-1"])
    store.advance_task("T-1", Stage.DONE)
    store.close()

    code = cli_module.main(["--project", str(project), "survivor-wave", "--tasks", "T-1,T-9", "--no-pr", "--json"])

    data = json.loads(capsys.readouterr().out)
    assert code == 0 and data["ok"] is True
    assert {t["task_id"]: (t["outcome"], t["reason"]) for t in data["tasks"]} == {
        "T-1": ("skipped", "already done"),
        "T-9": ("skipped", "no such task"),
    }
    assert cli_module.main(["--project", str(project), "survivor-wave", "--tasks", " ,", "--no-pr"]) == 2


# --- integration modes, repo state and runtime freshness ----------------------------------------------------------------------------


def _git(project: Path, *argv: str) -> str:
    import subprocess as sp

    proc = sp.run(["git", *argv], cwd=project, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _commit(project: Path, name: str) -> str:
    (project / name).write_text(name, encoding="utf-8")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", name)
    return _git(project, "rev-parse", "HEAD")


def _with_origin(tmp_path: Path, project: Path) -> Path:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(project, "remote", "add", "origin", str(origin))
    _git(project, "push", "-q", "-u", "origin", "HEAD")
    return origin


def _main_ref(project: Path) -> str:
    return _git(project, "symbolic-ref", "HEAD")


def _commit_on(project: Path, ref: str, name: str) -> str:
    """Add an empty-tree-changing commit on top of `ref` without touching the checkout."""
    tip = _git(project, "rev-parse", ref)
    tree = _git(project, "rev-parse", f"{tip}^{{tree}}")
    sha = _git(project, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit-tree", "-p", tip, "-m", name, tree)
    _git(project, "update-ref", ref, sha, tip)
    return sha


class GitRig(Rig):
    """A Rig whose `run_task` lands the finished task on `land_ref` the way a child `continue --integration-ref` would."""

    def __init__(self, project: Path, land_ref: str, **kwargs):
        super().__init__(project, **kwargs)
        self.land_ref = land_ref
        self.commits: dict[str, str] = {}

    def run_task(self, task_id: str, max_steps: int) -> RunResult:
        result = super().run_task(task_id, max_steps)
        if result.stop_reason == "DONE" and task_id not in self.commits:
            with self.lock:
                self.commits[task_id] = _commit_on(self.project, self.land_ref, f"task {task_id}")
        return result


def test_pr_mode_lands_on_the_staging_ref_and_never_advances_local_main(tmp_path: Path) -> None:
    from stagemesh.survivor_wave import STAGING_REF, git_repo_state, prepare_staging_ref

    store, project = make_store(tmp_path, ["T-1", "T-2"])
    _with_origin(tmp_path, project)
    main_ref = _main_ref(project)
    main_before = _git(project, "rev-parse", main_ref)
    assert prepare_staging_ref(project, main_ref) == main_before and _git(project, "rev-parse", STAGING_REF) == main_before

    rig = GitRig(project, STAGING_REF)
    hooks = rig.hooks()
    hooks.repo_state = git_repo_state(store, project, main_ref)
    report = run_wave(store, ["T-1", "T-2"], hooks, concurrency=1, integration_mode="pr", staging_ref=STAGING_REF)

    assert _git(project, "rev-parse", main_ref) == main_before  # local main did not move
    assert _git(project, "rev-parse", STAGING_REF) == rig.commits["T-2"]  # the work is on the staging ref, stacked
    assert report.main_moved is False and report.ok and report.repo_after.relation == "in_sync" and report.repo_after.ahead == 0
    assert report.wave_state == "needs_pr_merges"
    for task in report.tasks:
        assert (task.landing, task.ready_for_merge, task.pr_state) == ("pr_opened", True, "OPEN")  # opened, not "landed"


def test_pr_mode_flags_a_wave_that_moved_local_main_anyway(tmp_path: Path) -> None:
    from stagemesh.survivor_wave import git_repo_state

    store, project = make_store(tmp_path, ["T-1"])
    _with_origin(tmp_path, project)
    main_ref = _main_ref(project)
    rig = GitRig(project, main_ref)  # a child that ignores the staging ref and lands on main
    hooks = rig.hooks()
    hooks.repo_state = git_repo_state(store, project, main_ref)

    report = run_wave(store, ["T-1"], hooks, integration_mode="pr")

    assert report.main_moved and report.integration_violation and report.ok is False
    assert report.wave_state == "main_moved_unexpectedly" and report.repo_after.relation == "ahead"
    text = format_report(report)
    assert "LOCAL MAIN MOVED IN PR MODE" in text and "local main MOVED" in text


def test_local_mode_is_explicit_moves_main_reports_it_and_opens_no_pr(tmp_path: Path) -> None:
    from stagemesh.survivor_wave import git_repo_state

    store, project = make_store(tmp_path, ["T-1"])
    _with_origin(tmp_path, project)
    main_ref = _main_ref(project)
    main_before = _git(project, "rev-parse", main_ref)
    rig = GitRig(project, main_ref)
    hooks = rig.hooks()
    hooks.repo_state = git_repo_state(store, project, main_ref)

    report = run_wave(store, ["T-1"], hooks, integration_mode="local")

    task = report.tasks[0]
    assert rig.prs == [] and task.pr_url is None and task.ready_for_merge is False  # the PR is not a second integration path
    assert task.landing == "locally_integrated" and report.main_moved and report.ok
    assert report.wave_state == "local_main_advanced" and _git(project, "rev-parse", main_ref) != main_before
    text = format_report(report)
    assert "integration mode: local" in text and "local main MOVED" in text and "integrated into the local integration branch" in text
    with pytest.raises(ValueError):
        run_wave(store, ["T-1"], hooks, integration_mode="sideways")


@pytest.mark.parametrize("unproven", [None, "missing_candidate", "side_parent", "tip_not_candidate", "shared_candidate"])
def test_local_batch_reports_only_the_verified_first_parent_chain(tmp_path: Path, unproven: str | None) -> None:
    from stagemesh.survivor_wave import git_repo_state

    store, project = make_store(tmp_path, ["T-1", "T-2"])
    main_ref = _main_ref(project)
    earlier_finished = threading.Event()
    candidates = {}

    def integrate_earlier(rig, task_id):
        if unproven == "side_parent":
            side_ref = "refs/heads/side"
            _git(project, "branch", "side", main_ref)
            candidates[task_id] = _commit_on(project, side_ref, task_id)
        else:
            candidates[task_id] = _commit_on(project, main_ref, task_id)
        result = rig.finish_done(task_id, sha=candidates[task_id])
        earlier_finished.set()
        return result

    def integrate_later(rig, task_id):
        assert earlier_finished.wait(5)
        if unproven == "side_parent":
            parent = _git(project, "rev-parse", main_ref)
            tree = _git(project, "rev-parse", f"{parent}^{{tree}}")
            candidates[task_id] = _git(
                project, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                "commit-tree", "-p", parent, "-p", candidates["T-2"], "-m", task_id, tree,
            )
            _git(project, "update-ref", main_ref, candidates[task_id], parent)
        else:
            candidates[task_id] = _commit_on(project, main_ref, task_id)
        if unproven == "missing_candidate":
            with closing(rig.worker_store()) as worker:
                worker.advance_task(task_id, Stage.DONE)
            return RunResult("DONE")
        if unproven == "tip_not_candidate":
            _commit_on(project, main_ref, "unrelated target advance")
        sha = candidates["T-2"] if unproven == "shared_candidate" else candidates[task_id]
        return rig.finish_done(task_id, sha=sha)

    rig = Rig(project, {"T-1": integrate_later, "T-2": integrate_earlier})
    hooks = rig.hooks()
    hooks.repo_state = git_repo_state(store, project, main_ref)
    report = run_wave(store, ["T-1", "T-2"], hooks, concurrency=2, integration_mode="local")

    assert report.ok and [task.task_id for task in report.tasks] == ["T-1", "T-2"]
    assert all(task.outcome == "done" for task in report.tasks)
    if unproven is None:
        batch, = report.batch_results
        assert batch["task_ids"] == ["T-2", "T-1"]
        assert batch["combined_sha"] == candidates["T-1"] == report.repo_after.main_sha
        assert batch["intermediate_shas"] == [candidates["T-2"]]
        assert report.duplicate_runs_avoided == 1
    else:
        assert report.batch_results == [] and report.duplicate_runs_avoided == 0


def test_cli_defaults_to_pr_mode_and_passes_the_staging_ref_to_the_child_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    from stagemesh import survivor_wave

    parser = cli_module.build_parser()
    assert parser.parse_args(["survivor-wave", "--tasks", "1"]).integration == "pr"
    assert parser.parse_args(["survivor-wave", "--tasks", "1", "--integration", "local"]).integration == "local"
    with pytest.raises(SystemExit):
        parser.parse_args(["survivor-wave", "--tasks", "1", "--integration", "auto-merge"])

    seen: list[list[str]] = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return sp.CompletedProcess([], 0, json.dumps({"stop_reason": "DONE"}), "")

    monkeypatch.setattr(survivor_wave, "run_child_bounded", lambda argv, env, deadline, **_: fake_run(argv, env=env))
    survivor_wave.subprocess_task_runner(tmp_path, integration_ref=survivor_wave.STAGING_REF)("7", 3)
    survivor_wave.subprocess_task_runner(tmp_path)("7", 3)

    assert seen[0][-2:] == ["--integration-ref", "refs/heads/wave/staging"] and "--integration-ref" not in seen[1]
    assert parser.parse_args(["continue", "--task", "7", "--integration-ref", "refs/heads/x"]).integration_ref == "refs/heads/x"


def test_the_pr_branch_contains_the_candidate_commit_and_nothing_is_merged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    from stagemesh import survivor_wave
    from stagemesh.survivor_wave import (
        STAGING_REF,
        TaskRecord,
        git_gh_pr_opener,
        prepare_staging_ref,
    )

    _store, project = make_store(tmp_path, ["T-1"], publication=True)
    origin = _with_origin(tmp_path, project)
    _git(project, "remote", "set-url", "origin", "https://github.com/fixture/repo.git")
    main_ref = _main_ref(project)
    main_before = _git(project, "rev-parse", main_ref)
    prepare_staging_ref(project, main_ref)
    candidate = _commit_on(project, STAGING_REF, "feature")
    gh_calls: list[list[str]] = []
    real_run = sp.run
    created = False

    def fake_run(argv, **kwargs):
        nonlocal created
        if argv[0] == "gh":
            gh_calls.append(list(argv))
            if list(argv[1:3]) == ["pr", "list"]:
                prior = [_hosted_publication(candidate, main_ref.removeprefix("refs/heads/"))] if created else []
                return sp.CompletedProcess(argv, 0, json.dumps(prior), "")
            created = True
            return sp.CompletedProcess(argv, 0, "https://github.com/fixture/repo/pull/1\n", "")
        return _publication_transport(argv, kwargs, real_run, origin)

    monkeypatch.setattr(survivor_wave.subprocess, "run", fake_run)
    record = TaskRecord("T-1", title="the task", integrated_candidate=candidate)

    url = git_gh_pr_opener(project, base=main_ref.removeprefix("refs/heads/"))(record)

    assert url == "https://github.com/fixture/repo/pull/1"
    assert _git(project, "rev-parse", "refs/heads/wave/task-T-1") == candidate  # the PR branch is exactly the candidate
    assert _git(origin, "rev-parse", "refs/heads/wave/task-T-1") == candidate  # and it was pushed
    assert _git(project, "rev-parse", main_ref) == main_before and _git(origin, "rev-parse", main_ref) == main_before
    assert [call[2] for call in gh_calls] == ["list", "list", "create", "list"]
    assert not any(call[1:3] == ["pr", "merge"] or "--auto" in call for call in gh_calls)


def test_staging_ref_is_created_kept_when_stacked_moved_when_merged_and_refused_when_diverged(tmp_path: Path) -> None:
    from stagemesh.survivor_wave import STAGING_REF, prepare_staging_ref

    _store, project = make_store(tmp_path, ["T-1"])
    main_ref = _main_ref(project)
    base = _git(project, "rev-parse", main_ref)

    assert prepare_staging_ref(project, main_ref) == base  # absent: created at the base
    stacked = _commit_on(project, STAGING_REF, "a")
    assert prepare_staging_ref(project, main_ref) == stacked and _git(project, "rev-parse", STAGING_REF) == stacked  # earlier wave work kept
    _git(project, "update-ref", main_ref, stacked, base)  # its PR got merged into main
    _git(project, "update-ref", STAGING_REF, base)  # staging is now behind main
    assert prepare_staging_ref(project, main_ref) == stacked  # a stale ref moves up; nothing is lost
    _commit_on(project, STAGING_REF, "b")
    _commit_on(project, main_ref, "c")  # main moves on its own: staging and main now diverge
    staged = _git(project, "rev-parse", STAGING_REF)
    with pytest.raises(RuntimeError, match="diverged"):
        prepare_staging_ref(project, main_ref)
    assert _git(project, "rev-parse", STAGING_REF) == staged  # refused, and not moved


def test_stale_installed_runtime_is_detected_and_reported_not_silently_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    from stagemesh.runtime_freshness import check_runtime

    project = tmp_path / "proj"
    (project / "src" / "stagemesh").mkdir(parents=True)
    (project / "src" / "stagemesh" / "cli.py").write_text("", encoding="utf-8")
    scripts = project / ".stagemesh" / "tooling" / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    exe = scripts / "stagemesh.exe"
    exe.write_text("", encoding="utf-8")
    outputs = {"installed": "usage: stagemesh [-h] {init,status,worktrees}", "source": "usage: stagemesh [-h] {init,status,worktrees,survivor-wave}"}

    probes: dict[str, dict] = {}

    def fake_run(argv, **kwargs):
        probes["installed" if str(exe) == argv[0] else "source"] = kwargs.get("env") or {}
        return sp.CompletedProcess(argv, 0, outputs["installed" if str(exe) == argv[0] else "source"], "")

    monkeypatch.setenv("STAGEMESH_RUNTIME_HOME", str(tmp_path / "no-standalone-runtime"))  # hermetic: ignore this machine's runtime
    monkeypatch.setenv("PYTHONPATH", "leaked-src")
    from_source = str(project / "src" / "stagemesh" / "__init__.py")
    stale = check_runtime(project, runner=fake_run, running_file=from_source)

    assert stale.stale and stale.missing_from_installed == ["survivor-wave"] and stale.running_from_source
    assert "stale" in stale.message and "lacks survivor-wave" in stale.message and "running from source" in stale.message
    assert "PYTHONPATH" not in probes["installed"] and str(project / "src") in probes["source"]["PYTHONPATH"]  # the install is probed as installed
    assert "PYTHONPATH=src" in stale.message and "pip install --upgrade" in stale.message  # says what to do; changes nothing itself
    installed_copy = check_runtime(project, runner=fake_run, running_file=str(scripts / "site-packages" / "stagemesh" / "__init__.py"))
    assert installed_copy.stale and installed_copy.running_from_source is False and "not from source" in installed_copy.message
    outputs["installed"] = outputs["source"]
    fresh = check_runtime(project, runner=fake_run, running_file=from_source)
    assert fresh.stale is False and fresh.missing_from_installed == []


def test_report_separates_orphan_events_cleanable_resumable_and_done_unmerged_worktrees(tmp_path: Path) -> None:
    from stagemesh.survivor_wave import git_repo_state
    from stagemesh.workspaces import _task_key, worktree_root

    store, project = make_store(tmp_path, ["T-1", "T-2", "T-3"])
    _with_origin(tmp_path, project)
    main_ref = _main_ref(project)
    root = worktree_root(project)
    root.mkdir(parents=True, exist_ok=True)
    store.advance_task("T-1", Stage.DONE)  # done and already in main -> cleanable
    store.advance_task("T-2", Stage.DONE)  # done but only on a side commit -> waiting on a PR
    for task_id in ("T-1", "T-2", "T-3"):  # T-3 stays OPEN -> resumable
        _git(project, "worktree", "add", "-q", "--detach", str(root / _task_key(task_id)), "HEAD")
    _git(root / _task_key("T-2"), "-c", "user.email=a@b.c", "-c", "user.name=n", "commit", "-q", "--allow-empty", "-m", "unmerged")
    record_audit(store, ORPHAN_EVENT, {"task_id": "T-3"})

    state = git_repo_state(store, project, main_ref)()

    assert (state.cleanable_worktrees, state.done_unmerged_worktrees, state.resumable_worktrees) == (1, 1, 1)
    assert state.running_executions == 0 and state.active_claims == 0
    assert state.relation == "in_sync" and state.main_sha == state.origin_sha
    assert sorted(path.name for path in root.iterdir()) == sorted(_task_key(t) for t in ("T-1", "T-2", "T-3"))  # read-only: nothing cleaned

    rig = Rig(project, {"T-3": RunResult("MAX_STEPS", "stopped")})
    hooks = rig.hooks()
    hooks.repo_state = git_repo_state(store, project, main_ref)
    report = run_wave(store, ["T-3"], hooks, open_prs=False)
    data = report.to_dict()
    assert data["orphan_events_before"] == 1 and data["repo_before"]["orphan_events"] == 1  # event count and worktree counts are separate
    for key in ("active_claims", "running_executions", "cleanable_worktrees", "resumable_worktrees", "done_unmerged_worktrees", "ahead", "behind", "relation"):
        assert key in data["repo_after"]
    text = format_report(report)
    assert "worktrees: cleanable 1 -> 1" in text and "none were cleaned" in text and "active claims: 0; running executions: 0" in text


def test_hitting_the_step_cap_leaves_a_resumable_task_and_is_not_a_failure(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1"])
    rig = Rig(project, {"T-1": RunResult("MAX_STEPS", "stopped after 4 steps")})

    report = run_wave(store, ["T-1"], rig.hooks())

    task = report.tasks[0]
    assert (task.outcome, task.resumable, task.stop_reason, task.final_status) == ("open", True, "MAX_STEPS", "OPEN")
    assert report.ok and not report.stopped_early and rig.prs == [] and task.landing is None
    assert not store.has_active_claim("T-1") and list(store.running_executions()) == []
    assert "resumable: not a failure" in format_report(report)


def test_the_wave_has_no_merge_path_in_code_or_cli() -> None:
    import inspect

    from stagemesh import survivor_wave

    assert not any("merge" in name for name in survivor_wave.WaveHooks.__dataclass_fields__)
    source = inspect.getsource(survivor_wave.git_gh_pr_opener)
    assert '"merge"' not in source and "pr merge" not in source and "--auto" not in source
    assert "push" in source and "--force" not in source
    parser = cli_module.build_parser()
    for flag in ("--merge", "--auto-merge", "--force"):
        with pytest.raises(SystemExit):
            parser.parse_args(["survivor-wave", "--tasks", "1", flag])


def test_a_failing_pr_state_lookup_does_not_turn_an_opened_pr_into_a_failure(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1"])
    rig = Rig(project)
    hooks = rig.hooks()
    hooks.pr_state = lambda url: (_ for _ in ()).throw(OSError("gh timed out"))

    report = run_wave(store, ["T-1"], hooks)

    task = report.tasks[0]
    assert (task.landing, task.ready_for_merge, task.pr_state, task.pr_error) == ("pr_opened", True, "OPEN", None)
    assert report.wave_state == "needs_pr_merges"


def test_a_broken_repo_census_does_not_sink_the_wave_or_lose_the_report(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1"])
    rig = Rig(project)
    hooks = rig.hooks()
    hooks.repo_state = lambda: (_ for _ in ()).throw(RuntimeError("git exploded"))

    report = run_wave(store, ["T-1"], hooks)

    assert report.tasks[0].outcome == "done" and report.repo_before is None and report.repo_after is None and report.ok
    assert "repo state:" in format_report(report) and json.dumps(report.to_dict())


def test_done_work_with_no_pr_is_not_reported_as_ready(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1"])
    rig = Rig(project)

    report = run_wave(store, ["T-1"], rig.hooks(), open_prs=False)

    assert report.tasks[0].landing == "staged_not_published" and report.wave_state == "unpublished_work"
    assert rig.prs == []


def test_the_installed_commands_are_read_from_the_subcommand_list_not_the_first_braces(tmp_path: Path) -> None:
    import subprocess as sp

    from stagemesh.runtime_freshness import _help_commands

    text = "usage: stagemesh [-h] [--mode {a,b}] {init,status,survivor-wave} ..."

    assert _help_commands(["x"], lambda argv, **kw: sp.CompletedProcess(argv, 0, text, "")) == ["init", "status", "survivor-wave"]



@pytest.mark.parametrize("state", ["OPEN", "MERGED"])
def test_pr_publication_retry_reuses_exact_existing_pr_without_mutations(tmp_path: Path, monkeypatch, state) -> None:
    import subprocess as sp

    from stagemesh import survivor_wave
    from stagemesh.survivor_wave import TaskRecord, git_gh_pr_opener

    _store, project = make_store(tmp_path, ["T-1"], publication=True)
    sha = _git(project, "rev-parse", "HEAD")
    base = _main_ref(project).removeprefix("refs/heads/")
    calls = []
    real_run = sp.run

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if list(argv[:3]) == ["gh", "pr", "list"]:
            return sp.CompletedProcess(argv, 0, json.dumps([_hosted_publication(sha, base, state=state)]), "")
        assert argv[0] != "gh" and argv[1] not in {"branch", "push", "merge", "update-ref"}
        return real_run(argv, **kwargs)

    monkeypatch.setattr(survivor_wave.subprocess, "run", fake_run)
    record = TaskRecord("T-1", title="the task", integrated_candidate=sha)
    assert git_gh_pr_opener(project, base=base)(record) == "https://github.com/fixture/repo/pull/1"
    assert git_gh_pr_opener(project, base=base)(record) == "https://github.com/fixture/repo/pull/1"
    assert sum(list(argv[:3]) == ["gh", "pr", "list"] for argv in calls) == 2
    assert _git(project, "rev-parse", "HEAD") == sha


@pytest.mark.parametrize("mismatch", ["closed", "head", "base", "ambiguous"])
def test_pr_publication_retry_refuses_conflicting_or_closed_pr(tmp_path: Path, monkeypatch, mismatch) -> None:
    import subprocess as sp

    from stagemesh import survivor_wave
    from stagemesh.survivor_wave import TaskRecord, git_gh_pr_opener

    _store, project = make_store(tmp_path, ["T-1"], publication=True)
    sha = _git(project, "rev-parse", "HEAD")
    base = _main_ref(project).removeprefix("refs/heads/")
    prior = _hosted_publication(sha, base)
    prior.update({"closed": {"state": "CLOSED"}, "head": {"headRefOid": "f" * 40}, "base": {"baseRefName": "other"}}.get(mismatch, {}))
    prs = [prior, dict(prior)] if mismatch == "ambiguous" else [prior]
    real_run = sp.run

    def fake_run(argv, **kwargs):
        if list(argv[:3]) == ["gh", "pr", "list"]:
            return sp.CompletedProcess(argv, 0, json.dumps(prs), "")
        assert argv[0] != "gh" and argv[1] not in {"branch", "push", "merge", "update-ref"}
        return real_run(argv, **kwargs)

    monkeypatch.setattr(survivor_wave.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError):
        git_gh_pr_opener(project, base=base)(TaskRecord("T-1", integrated_candidate=sha))
    assert _git(project, "rev-parse", "HEAD") == sha



def test_retry_after_ambiguous_create_does_not_push_or_create_twice(tmp_path: Path, monkeypatch) -> None:
    import subprocess as sp

    from stagemesh import survivor_wave
    from stagemesh.survivor_wave import TaskRecord, git_gh_pr_opener

    _store, project = make_store(tmp_path, ["T-1"], publication=True)
    origin = _with_origin(tmp_path, project)
    _git(project, "remote", "set-url", "origin", "https://github.com/fixture/repo.git")
    base_ref = _main_ref(project)
    base = base_ref.removeprefix("refs/heads/")
    before = _git(project, "rev-parse", base_ref)
    prepare_staging = survivor_wave.prepare_staging_ref
    prepare_staging(project, base_ref)
    sha = _commit_on(project, survivor_wave.STAGING_REF, "verified work")
    created = {"value": False}
    calls = []
    real_run = sp.run

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if list(argv[:3]) == ["gh", "pr", "list"]:
            prs = [_hosted_publication(sha, base)] if created["value"] else []
            return sp.CompletedProcess(argv, 0, json.dumps(prs), "")
        if list(argv[:3]) == ["gh", "pr", "create"]:
            created["value"] = True
            return sp.CompletedProcess(argv, 1, "", "connection lost after server created PR")
        assert argv[0] != "gh"
        return _publication_transport(argv, kwargs, real_run, origin)

    monkeypatch.setattr(survivor_wave.subprocess, "run", fake_run)
    record = TaskRecord("T-1", integrated_candidate=sha)
    opener = git_gh_pr_opener(project, base=base)
    with pytest.raises(RuntimeError, match="connection lost"):
        opener(record)
    assert opener(record) == "https://github.com/fixture/repo/pull/1"
    assert sum(argv[:3] == ["gh", "pr", "create"] for argv in calls) == 1
    assert sum(argv[:2] == ["git", "push"] for argv in calls) == 1
    assert _git(origin, "rev-parse", "refs/heads/wave/task-T-1") == sha
    assert _git(project, "rev-parse", base_ref) == before


def test_missing_pr_opener_keeps_verified_delivery_resumable(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["T-1"])
    rig = Rig(project)
    hooks = rig.hooks()
    hooks.open_pr = None
    report = run_wave(store, ["T-1"], hooks)
    assert not report.ok and "PR opener unavailable" in report.stop_reason
    assert report.tasks[0].resumable and report.tasks[0].integration == "PASSED"
    assert store.get_task("T-1")["stage"] == Stage.INTEGRATE


def test_queue_stop_at_publication_boundary_is_not_reported_as_success(tmp_path: Path) -> None:
    from stagemesh.queue_control import QUEUE_CONTROL_EVENT

    store, project = make_store(tmp_path, ["T-1"])
    rig = Rig(project)
    hooks = rig.hooks()

    def main_sha():
        if rig.runs:
            record_audit(store, QUEUE_CONTROL_EVENT, {"state": "paused", "reason": "late operator stop"})
        return "a" * 40

    hooks.main_sha = main_sha
    report = run_wave(store, ["T-1"], hooks)
    assert not report.ok and report.stopped_early
    assert "queue admission paused" in report.stop_reason
    assert rig.prs == []
    assert report.tasks[0].resumable and report.tasks[0].landing == "staged_not_published"
    assert store.get_task("T-1")["stage"] == Stage.INTEGRATE


def test_keyboard_interrupt_requests_provider_termination_before_waiting_for_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stagemesh import survivor_wave
    from stagemesh.queue_control import QueueStopControl, latest_queue_control

    store, project = make_store(tmp_path, ["T-1"])
    started = threading.Event()
    stopped = threading.Event()

    def work(rig, task_id):
        worker_store = rig.worker_store()
        try:
            control = QueueStopControl(worker_store, task_id)
            started.set()
            deadline = time.monotonic() + 3
            while not control.blocks_admission() and time.monotonic() < deadline:
                time.sleep(0.01)
            if control.blocks_admission():
                stopped.set()
            return RunResult("STOPPED")
        finally:
            worker_store.close()

    def interrupt_wait(*_args, **_kwargs):
        assert started.wait(timeout=2)
        raise KeyboardInterrupt

    monkeypatch.setattr(survivor_wave, "wait", interrupt_wait)
    with pytest.raises(KeyboardInterrupt):
        run_wave(store, ["T-1"], Rig(project, {"T-1": work}).hooks(), open_prs=False)

    assert stopped.is_set()
    control = latest_queue_control(store)
    assert control is not None
    assert control["state"] == "stopping"
    assert control["terminate_running"] is True


@pytest.mark.parametrize("conflicting_fallback", [False, True])
def test_fallback_branch_retry_reuses_exact_ref_or_refuses_conflict(tmp_path: Path, monkeypatch, conflicting_fallback) -> None:
    import subprocess as sp

    from stagemesh import survivor_wave
    from stagemesh.survivor_wave import TaskRecord, git_gh_pr_opener

    _store, project = make_store(tmp_path, ["T-1"], publication=True)
    origin = _with_origin(tmp_path, project)
    _git(project, "remote", "set-url", "origin", "https://github.com/fixture/repo.git")
    base_ref = _main_ref(project)
    base = base_ref.removeprefix("refs/heads/")
    before = _git(project, "rev-parse", base_ref)
    survivor_wave.prepare_staging_ref(project, base_ref)
    sha = _commit_on(project, survivor_wave.STAGING_REF, "verified fallback candidate")
    _git(project, "branch", "wave/task-T-1", before)
    fallback = f"wave/task-T-1-{sha[:7]}"
    if conflicting_fallback:
        _git(project, "branch", fallback, before)
    calls = []
    creates = 0
    real_run = sp.run

    def fake_run(argv, **kwargs):
        nonlocal creates
        calls.append(list(argv))
        if list(argv[:3]) == ["gh", "pr", "list"]:
            return sp.CompletedProcess(argv, 0, "[]", "")
        if list(argv[:3]) == ["gh", "pr", "create"]:
            creates += 1
            return sp.CompletedProcess(argv, 1, "", "creation unavailable")
        assert argv[0] != "gh"
        return _publication_transport(argv, kwargs, real_run, origin)

    monkeypatch.setattr(survivor_wave.subprocess, "run", fake_run)
    opener = git_gh_pr_opener(project, base=base)
    record = TaskRecord("T-1", integrated_candidate=sha)
    if conflicting_fallback:
        with pytest.raises(RuntimeError, match="differs"):
            opener(record)
        assert _git(project, "rev-parse", f"refs/heads/{fallback}") == before
        assert not any(argv[:2] == ["git", "push"] for argv in calls)
        assert creates == 0
    else:
        with pytest.raises(RuntimeError, match="creation unavailable"):
            opener(record)
        # A nonzero CLI result does not prove that the hosting side effect never happened.
        with pytest.raises(RuntimeError, match="pr_creation_outcome_unknown"):
            opener(record)
        assert sum(argv[:3] == ["git", "branch", fallback] for argv in calls) == 1
        assert creates == 1
        assert _git(origin, "rev-parse", f"refs/heads/{fallback}") == sha
    assert _git(project, "rev-parse", base_ref) == before


def test_deferred_publication_never_clears_unknown_running_ownership(tmp_path: Path) -> None:
    from stagemesh.survivor_wave import store_leftover

    store, project = make_store(tmp_path, ["T-1"])
    rig = Rig(project)

    def retain_unknown_execution(rig, task_id):
        result = rig.finish_done(task_id)
        worker = rig.worker_store()
        try:
            worker.start_execution(task_id=task_id, claim_id=None, kind=ExecutionKind.REVIEW)
        finally:
            worker.close()
        return result

    rig.behaviour["T-1"] = retain_unknown_execution
    hooks = rig.hooks()
    hooks.leftover = store_leftover(store)
    report = run_wave(store, ["T-1"], hooks)
    assert not report.ok and "cleanup failure" in report.stop_reason
    assert rig.prs == [] and not report.tasks[0].ready_for_merge
    assert len(list(store.running_executions())) == 1
    assert store.get_task("T-1")["stage"] == Stage.DONE


def test_survivor_wave_serializes_exclusive_resource_conflicts(tmp_path: Path) -> None:
    from stagemesh.contracts import ChangeContract, canonical_contract_json

    task_ids = ["task-242", "task-270", "task-300"]
    store, project = make_store(tmp_path, task_ids)

    # Bind contracts: 242 and 270 share exclusive resource; 300 does not
    c242 = ChangeContract(objective="task 242", explicit=True, exclusive_resources=("shared-browser-port",))
    c270 = ChangeContract(objective="task 270", explicit=True, exclusive_resources=("shared-browser-port",))
    c300 = ChangeContract(objective="task 300", explicit=True, exclusive_resources=())

    for tid, contract in [("task-242", c242), ("task-270", c270), ("task-300", c300)]:
        canonical = canonical_contract_json(contract)
        store.bind_task_contract(tid, OLD, 1, hashlib.sha256(canonical.encode()).hexdigest(), canonical)

    active_tasks: set[str] = set()
    overlaps: list[tuple[str, str]] = []
    lock = threading.Lock()

    def work(rig, task_id):
        with lock:
            if "task-242" in active_tasks and task_id == "task-270":
                overlaps.append(("task-242", "task-270"))
            if "task-270" in active_tasks and task_id == "task-242":
                overlaps.append(("task-270", "task-242"))
            active_tasks.add(task_id)
        time.sleep(0.05)
        with lock:
            active_tasks.remove(task_id)
        return rig.finish_done(task_id)

    rig = Rig(project, {"task-242": work, "task-270": work, "task-300": work})
    report = run_wave(store, task_ids, rig.hooks(), concurrency=2, project=project)

    assert overlaps == [], "Tasks sharing exclusive resource ran concurrently!"
    assert all(task.outcome == "done" for task in report.tasks)


@pytest.mark.parametrize("observation", ["visible", "unavailable", "missing", "ambiguous", "fork", "wrong-branch", "wrong-url"])
def test_ambiguous_pr_create_reopens_before_reconciling_host_state(tmp_path, monkeypatch, observation):
    import subprocess as sp

    from stagemesh import survivor_wave
    from stagemesh.survivor_wave import TaskRecord, git_gh_pr_opener
    store, project = make_store(tmp_path, ["T-1"], publication=True)
    origin = _with_origin(tmp_path, project)
    _git(project, "remote", "set-url", "origin", "https://github.com/fixture/repo.git")
    base_ref = _main_ref(project)
    base = base_ref.removeprefix("refs/heads/")
    before = _git(project, "rev-parse", base_ref)
    survivor_wave.prepare_staging_ref(project, base_ref)
    sha = _commit_on(project, survivor_wave.STAGING_REF, "verified publication")
    host_state = tmp_path / "publication-host.json"
    host_state.write_text(json.dumps({"created": False, "observation": "visible"}), encoding="utf-8")
    calls = []
    real_run = sp.run
    url = "https://github.com/fixture/repo/pull/1"

    def host_edge(argv, **kwargs):
        calls.append(list(argv))
        state = json.loads(host_state.read_text(encoding="utf-8"))
        if list(argv[:3]) == ["gh", "pr", "list"]:
            if state["created"] and state["observation"] == "unavailable":
                return sp.CompletedProcess(argv, 1, "", "host lookup unavailable")
            pr = _hosted_publication(sha, base)
            observed = state["observation"]
            pr.update({"fork": {"isCrossRepository": True}, "wrong-branch": {"headRefName": "foreign"},
                       "wrong-url": {"url": "https://github.com/other/repo/pull/1"}}.get(observed, {}))
            prs = [pr, {**pr, "state": "MERGED"}] if observed == "ambiguous" else [pr]
            return sp.CompletedProcess(argv, 0, json.dumps(prs if state["created"] and observed != "missing" else []), "")
        if list(argv[:3]) == ["gh", "pr", "create"]:
            state["created"] = True
            host_state.write_text(json.dumps(state), encoding="utf-8")
            return sp.CompletedProcess(argv, 1, "", "lost acknowledgement after PR creation")
        assert argv[0] != "gh"
        return _publication_transport(argv, kwargs, real_run, origin)

    monkeypatch.setattr(survivor_wave.subprocess, "run", host_edge)
    record = TaskRecord("T-1", integrated_candidate=sha)
    try:
        with pytest.raises(RuntimeError, match="lost acknowledgement"):
            git_gh_pr_opener(project, base=base)(record)
        database = store.db_path
        store.close()
        store = Store(database)
        host_state.write_text(json.dumps({"created": True, "observation": observation}), encoding="utf-8")
        reconstructed = git_gh_pr_opener(project, base=base)
        if observation == "visible":
            assert reconstructed(record) == url
        else:
            with pytest.raises(RuntimeError):
                reconstructed(record)
        assert sum(argv[:3] == ["gh", "pr", "create"] for argv in calls) == 1
        assert sum(argv[:2] == ["git", "push"] for argv in calls) == 1
        host_state.write_text(json.dumps({"created": True, "observation": "visible"}), encoding="utf-8")
        assert git_gh_pr_opener(project, base=base)(record) == url
        assert _git(origin, "rev-parse", "refs/heads/wave/task-T-1") == sha
        assert _git(project, "rev-parse", base_ref) == before
    finally:
        store.close()


@pytest.mark.parametrize("failure", ["push-denied", "deadline", "missing-executable", "timeout", "interrupted"])
def test_pr_creation_recovery_distinguishes_proven_no_start_from_unknown(tmp_path, monkeypatch, failure):
    import subprocess

    from stagemesh import delivery_state, survivor_wave
    from stagemesh.delivery_state import PR_CREATION_INTENT, PR_CREATION_NOT_STARTED

    store, project = make_store(tmp_path, ["T-1"], publication=True)
    base = _main_ref(project).removeprefix("refs/heads/")
    sha = _git(project, "rev-parse", "HEAD")
    _git(project, "remote", "add", "origin", "https://github.com/fixture/repo.git")
    _git(project, "update-ref", f"refs/remotes/origin/{base}", sha)
    branch = "wave/task-T-1"
    pushed = attempted = created = 0
    now = 0.0
    real_run = subprocess.run

    if failure == "deadline":
        real_reserve = delivery_state.reserve_pr_creation

        def reserve_then_expire(*args):
            nonlocal now
            intent_id = real_reserve(*args)
            now = 10.0
            return intent_id

        monkeypatch.setattr(delivery_state, "reserve_pr_creation", reserve_then_expire)

    def host_edge(argv, **kwargs):
        nonlocal pushed, attempted, created
        if tuple(argv[:2]) == ("git", "push"):
            assert argv[2:] == ("https://github.com/fixture/repo.git", f"{sha}:refs/heads/{branch}")
            pushed += 1
            if failure == "push-denied" and pushed == 1:
                return subprocess.CompletedProcess(argv, 1, "", "remote permission denied")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if tuple(argv[:3]) == ("gh", "pr", "create"):
            attempted += 1
            assert list(store.task_audit_events(PR_CREATION_INTENT, "T-1"))
            if attempted == 1:
                if failure == "missing-executable":
                    return real_run((str(project / "no-such-gh-executable"),), **kwargs)
                if failure == "timeout":
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                if failure == "interrupted":
                    raise KeyboardInterrupt
            created += 1
            return subprocess.CompletedProcess(argv, 0, "https://github.com/fixture/repo/pull/1", "")
        if tuple(argv[:3]) == ("gh", "pr", "list"):
            prior = [_hosted_publication(sha, base)] if created and argv[argv.index("--head") + 1] == branch else []
            return subprocess.CompletedProcess(argv, 0, json.dumps(prior), "")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(survivor_wave.subprocess, "run", host_edge)
    record = survivor_wave.TaskRecord("T-1", integrated_candidate=sha)
    opener = survivor_wave.git_gh_pr_opener(project, base=base, clock=lambda: now)
    opener.set_deadline(10.0)
    exception_type = {"missing-executable": FileNotFoundError, "timeout": subprocess.TimeoutExpired,
                      "interrupted": KeyboardInterrupt}.get(failure, RuntimeError)
    reason = {"deadline": "deadline_before_spawn", "missing-executable": "executable_not_found"}.get(failure)
    try:
        with pytest.raises(exception_type):
            opener(record)
        assert created == 0
        intents = list(store.task_audit_events(PR_CREATION_INTENT, "T-1"))
        assert len(intents) == (failure != "push-denied")
        no_starts = [json.loads(row["payload"]) for row in store.task_audit_events(PR_CREATION_NOT_STARTED, "T-1")]
        if reason is not None:
            assert len(no_starts) == 1
            assert no_starts[0]["reason"] == reason
            assert no_starts[0]["intent_id"] == intents[0]["id"]
            assert no_starts[0]["intent_digest"] == json.loads(intents[0]["payload"])["intent_digest"]
        else:
            assert not no_starts
        store.close()
        store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
        retry = survivor_wave.git_gh_pr_opener(project, base=base)
        if failure in {"timeout", "interrupted"}:
            with pytest.raises(RuntimeError, match="pr_creation_outcome_unknown"):
                retry(record)
            assert (pushed, attempted, created) == (1, 1, 0)
            return
        assert retry(record) == "https://github.com/fixture/repo/pull/1"
        tree = _git(project, "rev-parse", f"{sha}^{{tree}}")
        drifted = _git(project, "commit-tree", tree, "-p", sha, "-m", "unrelated local branch change")
        _git(project, "update-ref", f"refs/heads/{branch}", drifted)
        assert survivor_wave.git_gh_pr_opener(project, base=base)(record) == "https://github.com/fixture/repo/pull/1"
        assert _git(project, "rev-parse", f"refs/heads/{branch}") == drifted
        assert (pushed, created) == (2, 1)
        assert len(list(store.task_audit_events(PR_CREATION_INTENT, "T-1"))) == (2 if reason else 1)
    finally:
        store.close()


@pytest.fixture
def pr_creation_ledger(tmp_path):
    store = Store(tmp_path / "creation.db")
    store.migrate()
    store.upsert_task("publication", source="github", source_id="T-1")
    identity = {"task_id": "T-1", "repository": "fixture/repo", "base": "main",
                "head_ref": "wave/task-T-1", "candidate_sha": "a" * 40, "policy_digest": None}
    try:
        yield store, identity
    finally:
        store.close()


def test_pr_creation_intent_reopens_without_second_reservation(pr_creation_ledger):
    from stagemesh.delivery_state import PR_CREATION_INTENT, pr_creation_consumed, reserve_pr_creation
    store, identity = pr_creation_ledger
    reserve_pr_creation(store, identity)
    reopened = Store(store.db_path)
    try:
        assert pr_creation_consumed(reopened, identity)
        with pytest.raises(RuntimeError, match="pr_creation_outcome_unknown"):
            reserve_pr_creation(reopened, identity)
        assert len(list(reopened.task_audit_events(PR_CREATION_INTENT, "T-1"))) == 1
    finally:
        reopened.close()


def test_pr_creation_no_start_cannot_release_a_later_reservation(pr_creation_ledger):
    from stagemesh.delivery_state import pr_creation_consumed, record_pr_creation_not_started, reserve_pr_creation

    store, identity = pr_creation_ledger
    first = reserve_pr_creation(store, identity)
    with pytest.raises(RuntimeError, match="pr_creation_no_start_invalid"):
        record_pr_creation_not_started(store, "T-1", first, "timeout")
    assert pr_creation_consumed(store, identity)
    record_pr_creation_not_started(store, "T-1", first, "deadline_before_spawn")
    assert not pr_creation_consumed(store, identity)
    second = reserve_pr_creation(store, identity)
    assert second != first
    with pytest.raises(RuntimeError, match="pr_creation_no_start_invalid"):
        record_pr_creation_not_started(store, "T-1", first, "deadline_before_spawn")
    assert pr_creation_consumed(store, identity)


@pytest.mark.parametrize("field", ["task_id", "intent_id", "intent_digest"])
def test_pr_creation_mismatched_no_start_receipt_fails_closed(pr_creation_ledger, field):
    from stagemesh.delivery_state import PR_CREATION_INTENT, PR_CREATION_NOT_STARTED, pr_creation_consumed, reserve_pr_creation

    store, identity = pr_creation_ledger
    intent_id = reserve_pr_creation(store, identity)
    original = next(iter(store.task_audit_events(PR_CREATION_INTENT, "T-1")))
    receipt = {"version": 1, "task_id": "T-1", "intent_id": intent_id, "reason": "executable_not_found",
               "intent_digest": json.loads(original["payload"])["intent_digest"]}
    receipt[field] = "different"
    store.add_audit_event(PR_CREATION_NOT_STARTED, receipt)
    with pytest.raises(RuntimeError, match="pr_creation_history_invalid"):
        pr_creation_consumed(store, identity)


@pytest.mark.parametrize(("field", "value"), [
    ("repository", "other/repo"), ("base", "other"), ("head_ref", "wave/other"),
    ("candidate_sha", "b" * 40), ("policy_digest", "c" * 64),
])
def test_pr_creation_unknown_authority_cannot_reset_intent(pr_creation_ledger, field, value):
    from stagemesh.delivery_state import PR_CREATION_INTENT, reserve_pr_creation
    store, identity = pr_creation_ledger
    reserve_pr_creation(store, identity)
    with pytest.raises(RuntimeError, match="pr_creation_authority_changed"):
        reserve_pr_creation(store, {**identity, field: value})
    assert len(list(store.task_audit_events(PR_CREATION_INTENT, "T-1"))) == 1


@pytest.mark.parametrize("mutation", ["duplicate", "digest", "version", "extra"])
def test_pr_creation_malformed_history_fails_closed(pr_creation_ledger, mutation):
    from stagemesh.delivery_state import PR_CREATION_INTENT, pr_creation_consumed, reserve_pr_creation
    store, identity = pr_creation_ledger
    reserve_pr_creation(store, identity)
    row = next(iter(store.task_audit_events(PR_CREATION_INTENT, "T-1")))
    payload = json.loads(row["payload"])
    if mutation == "duplicate":
        store.add_audit_event(PR_CREATION_INTENT, payload)
    else:
        payload.update({"intent_digest": "f" * 64} if mutation == "digest" else
                       {"version": True} if mutation == "version" else {"extra": True})
        store.conn.execute("UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
        store.conn.commit()
    with pytest.raises(RuntimeError, match="pr_creation_history_invalid"):
        pr_creation_consumed(store, identity)


def test_pr_creation_published_predecessor_allows_new_candidate_only(pr_creation_ledger):
    from stagemesh.delivery_state import pr_creation_consumed, record_publication, reserve_pr_creation
    store, identity = pr_creation_ledger
    reserve_pr_creation(store, identity)
    record_publication(store, "T-1", "https://github.com/fixture/repo/pull/1", identity["candidate_sha"], "main")
    reserve_pr_creation(store, {**identity, "candidate_sha": "b" * 40, "head_ref": "wave/task-T-1-bbbbbbb"})
    assert pr_creation_consumed(store, {**identity, "candidate_sha": "b" * 40, "head_ref": "wave/task-T-1-bbbbbbb"})


def test_pr_creation_concurrent_reservations_allow_one_writer(pr_creation_ledger):
    from concurrent.futures import ThreadPoolExecutor

    from stagemesh.delivery_state import PR_CREATION_INTENT, reserve_pr_creation
    store, identity = pr_creation_ledger
    barrier = threading.Barrier(2)
    def reserve():
        own = Store(store.db_path)
        try:
            barrier.wait(timeout=5)
            try:
                reserve_pr_creation(own, identity)
                return "reserved"
            except RuntimeError as exc:
                return str(exc).split(":", 1)[0]
        finally:
            own.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: reserve(), range(2)))
    assert sorted(outcomes) == ["pr_creation_outcome_unknown", "reserved"]
    assert len(list(store.task_audit_events(PR_CREATION_INTENT, "T-1"))) == 1


@pytest.mark.parametrize("missing", ["candidate_sha", "repository", "pr_url"])
def test_pr_creation_incomplete_publication_cannot_release_intent(pr_creation_ledger, missing):
    from stagemesh.delivery_state import PR_PUBLISHED, reserve_pr_creation
    store, identity = pr_creation_ledger
    reserve_pr_creation(store, identity)
    publication = {"task_id": "T-1", "candidate_sha": identity["candidate_sha"],
                   "head_sha": identity["candidate_sha"], "base": "main", "repository": "fixture/repo",
                   "pr_url": "https://github.com/fixture/repo/pull/1"}
    del publication[missing]
    store.add_audit_event(PR_PUBLISHED, publication)
    with pytest.raises(RuntimeError, match="pr_creation_authority_changed"):
        reserve_pr_creation(store, {**identity, "candidate_sha": "b" * 40})


@pytest.mark.parametrize("payload", ["{", "null", "[]", '{"version": 1}'])
def test_pr_creation_unreadable_identity_cannot_disappear(pr_creation_ledger, payload):
    from stagemesh.delivery_state import PR_CREATION_INTENT, reserve_pr_creation
    store, identity = pr_creation_ledger
    reserve_pr_creation(store, identity)
    store.conn.execute("UPDATE audit_events SET payload=? WHERE event_type=?", (payload, PR_CREATION_INTENT))
    store.conn.commit()
    with pytest.raises(RuntimeError, match="pr_creation_history_invalid"):
        reserve_pr_creation(store, identity)
    assert store.conn.execute("SELECT count(*) FROM audit_events WHERE event_type=?", (PR_CREATION_INTENT,)).fetchone()[0] == 1


def _hosted_publication(sha, base, *, branch="wave/task-T-1", number=1, state="OPEN"):
    return {"url": f"https://github.com/fixture/repo/pull/{number}", "state": state,
            "headRefOid": sha, "baseRefName": base, "headRefName": branch, "isCrossRepository": False}


def _publication_transport(argv, kwargs, real_run, origin):
    # Only the external transport edge is redirected. Production destination binding,
    # immutable refspec, and the actual Git push into a disposable remote all run.
    if list(argv[:2]) == ["git", "push"]:
        assert argv[2] == "https://github.com/fixture/repo.git"
        argv = [*argv[:2], str(origin), *argv[3:]]
    return real_run(argv, **kwargs)


@pytest.mark.parametrize("mutation", ["none", "fetch", "push", "multiple", "rewrite", "url-alias", "push-alias", "local"])
def test_pr_creation_destination_binds_real_git_configuration(tmp_path, mutation):
    import subprocess
    from stagemesh.survivor_wave import _publication_push_destination
    store, project = make_store(tmp_path, ["T-1"], publication=True)
    try:
        _git(project, "remote", "add", "origin", "https://github.com/fixture/repo.git")
        if mutation == "fetch":
            _git(project, "remote", "set-url", "origin", "https://github.com/other/repo.git")
        elif mutation == "push":
            _git(project, "remote", "set-url", "--push", "origin", "https://github.com/other/repo.git")
        elif mutation == "multiple":
            _git(project, "config", "--add", "remote.origin.pushurl", "https://github.com/fixture/repo.git")
            _git(project, "config", "--add", "remote.origin.pushurl", "https://github.com/other/repo.git")
        elif mutation == "rewrite":
            _git(project, "config", "url.https://github.com/other/.insteadOf", "https://github.com/fixture/")
        elif mutation in {"url-alias", "push-alias"}:
            option = "pushurl" if mutation == "push-alias" else "url"
            _git(project, "config", f"remote.https://github.com/fixture/repo.git.{option}", "https://github.com/other/repo.git")
            assert _git(project, "remote", "get-url", "--push", "--all", "origin") == "https://github.com/fixture/repo.git"
            assert _git(project, "remote", "get-url", "--push", "--all", "https://github.com/fixture/repo.git") == "https://github.com/other/repo.git"
        elif mutation == "local":
            _git(project, "remote", "set-url", "origin", str(tmp_path / "bare.git"))
        def execute(*argv, check=True):
            return subprocess.run(argv, cwd=project, capture_output=True, text=True, check=check, timeout=10)
        if mutation == "none":
            assert _publication_push_destination("fixture/repo", execute) == "https://github.com/fixture/repo.git"
        else:
            with pytest.raises(RuntimeError, match="pr_creation_remote_invalid"):
                _publication_push_destination("fixture/repo", execute)
    finally:
        store.close()


def test_unstructured_child_refusal_keeps_its_cause_and_only_tracebacks_are_crashes() -> None:
    from stagemesh.survivor_wave import classify_unstructured_child_output as classify

    qualification = classify("", "provider_qualification_command_changed: claude", 2)
    assert qualification.stop_reason == "REFUSED:provider_qualification" and "command_changed" in qualification.message
    assert classify("", "target selection error: no such task", 2).stop_reason == "REFUSED:target_selection"
    assert classify("", "continue refused: task has an existing live stage execution", 2).stop_reason == "REFUSED:stage_dispatch"
    assert classify("", "Traceback (most recent call last):\n  ...\nprovider_qualification_x", 1).stop_reason == "RUNNER_CRASH"
    assert classify("", "", 3).stop_reason == "RUNNER_CRASH"
    assert classify("", "boom", 3).stop_reason == "RUNNER_CRASH"


def test_a_hung_task_child_is_killed_after_the_window_deadline_and_reported_as_a_crash() -> None:
    import sys
    import time

    from stagemesh.survivor_wave import classify_unstructured_child_output, run_child_bounded

    started = time.time()
    done = run_child_bounded([sys.executable, "-c", "import time; time.sleep(60)"], dict(__import__("os").environ), started, grace=0.5)
    assert time.time() - started < 20
    assert "process tree was stopped" in done.stderr
    result = classify_unstructured_child_output(done.stdout, done.stderr, done.returncode)
    assert result.stop_reason == "RUNNER_CRASH" and "window deadline" in result.message


def test_a_child_that_finishes_inside_the_deadline_is_returned_unchanged() -> None:
    import sys
    import time

    from stagemesh.survivor_wave import run_child_bounded

    done = run_child_bounded([sys.executable, "-c", "print('{\"stop_reason\": \"DONE\"}')"], dict(__import__("os").environ), time.time() + 60)
    assert done.returncode == 0 and "DONE" in done.stdout
    unbounded = run_child_bounded([sys.executable, "-c", "print('ok')"], dict(__import__("os").environ), None)
    assert unbounded.stdout.strip() == "ok"
