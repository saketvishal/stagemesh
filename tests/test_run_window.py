"""Unattended run window. No provider, no network, no real `gh`: hooks, PR lister, runtime check and provider check are fakes."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

import pytest
from stabilization_support import _brief_text
from test_survivor_wave import Rig, make_store

import stagemesh.cli as cli_module
import stagemesh.run_window as rw
from stagemesh import readiness
from stagemesh.autonomy.gitfacts import GitFacts
from stagemesh.block_kinds import BlockKind, record_block
from stagemesh.contract_binding import bind_task_contract
from stagemesh.delivery_followup import follow_up_argv
from stagemesh.diagnosis import TOOL_FAILURE_EVENT
from stagemesh.domain import ExecutionKind, Stage
from stagemesh.runtime_freshness import RuntimeFreshness
from stagemesh.survivor_wave import ORPHAN_EVENT, RepoState, RunResult, TaskRecord, WaveReport
from stagemesh.window_journal import last_window, record_started

FRESH = RuntimeFreshness(running_from="src", running_from_source=True, installed_cli="x", source_cli="y")
STALE = RuntimeFreshness(installed_cli="C:/x/stagemesh.exe", missing_from_installed=["run-window"], stale=True, refresh_command="python bootstrap")
IN_SYNC = RepoState(main_ref="main", main_sha="a" * 40, origin_sha="a" * 40, relation="in_sync")


def OK_PROVIDERS(store, config, strict_live):
    return rw.Check("providers", True, "fake providers")


@pytest.fixture(autouse=True)
def _no_real_runtime_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readiness, "check_runtime", lambda project: FRESH)  # build_readiness would otherwise run two CLI subprocesses
    monkeypatch.setattr(readiness, "active_cooldowns", lambda store, seconds: [])
    monkeypatch.setattr(rw, "_remote_baseline", lambda project, base_ref, *, plan: GitFacts(project).resolve(base_ref))


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def window(tmp_path: Path, ids: list[str], behaviour: dict | None = None, **opts):
    store, project = make_store(tmp_path, ids)
    # These fake lifecycle runners model ready coding tasks. PLAN/verification
    # now have separate capacity; phase-specific tests set those stages explicitly.
    for task_id in ids:
        store.advance_task(task_id, Stage.IMPLEMENT)
    rig = Rig(project, behaviour)
    hooks = rig.hooks()
    hooks.repo_state = lambda: IN_SYNC
    options = rw.WindowOptions(report_path=tmp_path / "out" / "window.json", **opts)
    run_kwargs = {
        "runtime": opts.pop("_runtime", FRESH),
        "list_prs": lambda project: [],
        "provider_check": OK_PROVIDERS,
        "clock": Clock(),
    }
    config = cli_module.load_config(project)
    return store, project, rig, hooks, options, config, run_kwargs


def go(tmp_path: Path, ids: list[str], behaviour: dict | None = None, hooks_edit=None, **opts):
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ids, behaviour, **opts)
    if hooks_edit:
        hooks_edit(hooks, rig, store)
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", staging_ref="refs/heads/wave/staging", **kwargs)
    return report, store, rig, options


# --- parsing and selection -------------------------------------------------------------------------------------------------------


def test_read_only_selection_reuses_one_workload_check(tmp_path, monkeypatch):
    import stagemesh.workload_preflight as workload

    store, project, _rig, _hooks, _options, _config, _kwargs = window(tmp_path, ["1", "2", "3"])
    calls = []
    preflight = workload.preflight_workload

    def observe(root, ledger):
        calls.append(root)
        return preflight(root, ledger)

    monkeypatch.setattr(workload, "preflight_workload", observe)
    monkeypatch.setattr(rw, "preflight_workload", observe)
    try:
        changes = store.conn.total_changes
        selected, _ = rw.select_tasks(store, attempted=set(), limit=3, project=project)
        assert selected == ["1", "2", "3"]
        assert calls == [project]
        assert store.conn.total_changes == changes
    finally:
        store.close()


@pytest.mark.parametrize(("text", "seconds"), [("2h", 7200), ("90m", 5400), ("45s", 45), ("1.5h", 5400), ("30", 30), (" 2H ", 7200)])
def test_durations_parse(text: str, seconds: float) -> None:
    assert rw.parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "abc", "0h", "-5m", "2 hours"])
def test_bad_durations_are_rejected(text: str) -> None:
    with pytest.raises(ValueError, match="duration must look like"):
        rw.parse_duration(text)


def test_missing_accountable_approval_reports_the_exact_operator_action(tmp_path: Path) -> None:
    report, store, _rig, _options = go(
        tmp_path,
        ["1"],
        {"1": RunResult("REFUSED:approval_missing", "no approval artifact exists for this task", 1)},
    )
    try:
        assert report.ok is False
        assert report.exit_code == rw.EXIT_STOPPED
        assert report.stop_reason is not None and "refused before delivery" in report.stop_reason
        assert "operator approval required" in report.next_command
        assert "stagemesh approve-planning --task 1" in report.next_command
        assert "run-window" not in report.next_command
    finally:
        store.close()


def test_closed_source_does_not_leave_a_stale_planning_approval_action(tmp_path: Path) -> None:
    report, store, _rig, _options = go(
        tmp_path,
        ["1"],
        {"1": RunResult("REFUSED:approval_missing", "no approval artifact exists for this task", 1)},
    )
    try:
        store.conn.execute(
            "UPDATE tasks SET source='github', source_id='1' WHERE id='1'"
        )
        store.cache_source(
            "github",
            "1",
            {"state": "CLOSED", "eligible": False, "eligibility_reason": "source issue is closed"},
            "CLOSED",
        )

        guidance = rw.next_command(report, store)

        assert guidance == "nothing to do: no eligible work left"
        assert "approve-planning" not in guidance
    finally:
        store.close()


def test_planning_human_decision_is_not_hidden_by_resume_or_other_approvals(tmp_path: Path) -> None:
    report, store, _rig, _options = go(
        tmp_path,
        ["1", "2"],
        {
            "1": RunResult(
                "REFUSED:planning_gate",
                "independent planning challenge requires a human decision: confirm whether this task is authorized",
                1,
            ),
            "2": RunResult("REFUSED:approval_missing", "no approval artifact exists for this task", 1),
        },
    )
    try:
        assert report.next_command.startswith("operator decision required for task(s) 1")
        assert "record their answers or corrected context" in report.next_command
        assert "current-protocol decisions require a revised frozen plan" in report.next_command
        assert "refresh-planning-challenge" not in report.next_command
        assert "approve-planning --task 1" not in report.next_command
        assert "approve-planning --task 2" not in report.next_command
    finally:
        store.close()


def test_current_protocol_planning_decision_does_not_suggest_reroll(tmp_path: Path) -> None:
    report, store, _rig, _options = go(
        tmp_path,
        ["1"],
        {
            "1": RunResult(
                "REFUSED:planning_gate",
                "independent planning challenge requires a human decision: choose the retention period",
                1,
            )
        },
    )
    try:
        assert "current-protocol decisions require a revised frozen plan" in report.next_command
        assert "refresh-planning-challenge" not in report.next_command
    finally:
        store.close()


def test_remaining_planning_findings_do_not_suggest_an_identical_resume(
    tmp_path: Path,
) -> None:
    report, store, _rig, _options = go(
        tmp_path,
        ["138"],
        {
            "138": RunResult(
                "REFUSED:planning_gate",
                "independent planning challenge requires the spec to be revised; "
                "18 finding(s) saved to .stagemesh/planning/138.challenge.json",
                1,
            )
        },
    )
    try:
        assert report.next_command.startswith("planning revision still required for task(s) 138")
        assert ".stagemesh/planning/138.challenge.json" in report.next_command
        assert "bounded automatic planner revision limit was reached" in report.next_command
        assert "stagemesh run-window" not in report.next_command
    finally:
        store.close()


def test_external_evidence_block_is_the_next_action_not_an_unrelated_closed_issue() -> None:
    report = rw.WindowReport(
        "evidence-block",
        rw.WindowOptions(),
        started_at=100.0,
        finished_at=110.0,
        not_selected={
            "137": (
                "GitHub issue is closed; next: reopen it only if the work is still required, "
                "then rerun stagemesh init"
            )
        },
        waves=[
            WaveReport(
                tasks=[
                    TaskRecord(
                        "138",
                        outcome="blocked",
                        reason=(
                            "BLOCKED_EXTERNAL_DEPENDENCY: browser review and internal acceptance "
                            "are required for the existing candidate"
                        ),
                    )
                ]
            )
        ],
    )
    report.next_command = rw.next_command(report)

    assert report.tasks[0].outcome == "blocked"
    assert report.next_command.startswith("stagemesh diagnose --task 138")
    assert "implementation will not be rerun" in report.next_command
    assert "reopen" not in report.next_command
    output = rw.format_window_report(report)
    assert "ended: attempted work is blocked; see the task reason and next action" in output
    assert "ended: no eligible work left" not in output

    persisted = rw.WindowReport(
        "persisted-evidence-block",
        rw.WindowOptions(),
        started_at=200.0,
        finished_at=210.0,
        not_selected={
            "137": (
                "GitHub issue is closed; next: reopen it only if the work is still required, "
                "then rerun stagemesh init"
            ),
            "138": (
                "BLOCKED_EXTERNAL_DEPENDENCY: external evidence is required for the existing candidate; "
                "implementation is not the missing work"
            ),
        },
    )
    persisted.next_command = rw.next_command(persisted)

    assert persisted.next_command.startswith("stagemesh diagnose --task 138")
    assert "reopen" not in persisted.next_command
    persisted_output = rw.format_window_report(persisted)
    assert "ended: selected work is blocked on external evidence" in persisted_output
    assert "ended: no eligible work left" not in persisted_output


def test_legacy_browser_decision_block_resumes_independent_review_without_operator_command(tmp_path: Path) -> None:
    store, _project = make_store(tmp_path, ["138"])
    store.advance_task("138", Stage.REVIEW)
    record_block(
        store,
        "138",
        BlockKind.HUMAN_DECISION,
        "verified exact-candidate browser captures are ready for visual review",
        stage=str(Stage.REVIEW),
        candidate_sha="a" * 40,
        detail={"failure_code": "browser_evidence_decision_required"},
    )
    report = rw.WindowReport(
        "browser-decision",
        rw.WindowOptions(),
        waves=[
            WaveReport(
                tasks=[
                    TaskRecord(
                        "138",
                        outcome="blocked_needs_decision",
                        reason="BLOCKED_HUMAN_DECISION: verified captures require a decision",
                    )
                ]
            )
        ],
    )

    command = rw.next_command(report, store)

    assert command.startswith("stagemesh run-window")
    assert "continue to independent review" in command
    assert "decide-browser" not in command


def test_multiple_planning_decisions_never_print_a_fake_combined_command(tmp_path: Path) -> None:
    report, store, _rig, _options = go(
        tmp_path,
        ["1", "2"],
        {
            "1": RunResult(
                "REFUSED:planning_gate",
                "independent planning challenge requires a human decision: confirm whether this task is authorized",
                1,
            ),
            "2": RunResult(
                "REFUSED:planning_gate",
                "independent planning challenge requires a human decision: choose the retention period",
                1,
            ),
        },
    )
    try:
        assert "task(s) 1, 2" in report.next_command
        assert "refresh-planning-challenge --task" not in report.next_command
    finally:
        store.close()


def test_human_scope_summary_omits_full_exclusion_dump() -> None:
    scope = {
        "label": "mobile",
        "matching": 2,
        "eligible": 0,
        "blocked": 2,
        "excluded": 129,
        "exclusions": [
            {"task_id": str(task_id), "reason": "blocked"}
            for task_id in range(1, 130)
        ],
        "out_of_scope_dependencies": [],
        "source_fresh": True,
    }

    report = rw.WindowReport("scope-test", rw.WindowOptions(), scope=scope)
    human = rw.format_window_report(report)

    assert rw._format_scope_summary(scope) == (
        "label 'mobile'; 0 eligible of 2 matching; 2 blocked; 129 excluded"
    )
    assert "scope: label 'mobile'; 0 eligible of 2 matching" in human
    assert "task_id" not in human
    assert report.to_dict()["scope"] == scope


def test_human_left_alone_task_ids_are_bounded() -> None:
    rendered = rw._format_task_ids([str(task_id) for task_id in range(1, 130)])

    assert rendered == "1, 2, 3, 4, 5, 6, 7, 8, ... (+121 more)"
    assert len(rendered) < 60


def test_cli_human_plan_compacts_left_alone_tasks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_run_ready import _project

    from stagemesh.persistence import Store

    task_ids = [str(task_id) for task_id in range(1, 21)]
    project = _project(
        tmp_path,
        task_ids,
        labels={task_id: ["mobile" if task_id == "1" else "other"] for task_id in task_ids},
    )
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    cli_module._sync_all_sources(store, project, cli_module.load_config(project), None)
    store.close()
    monkeypatch.setattr(rw, "check_runtime", lambda project: FRESH)

    argv = [
        "--project", str(project), "run-window", "--plan", "--label", "mobile",
        "--report", str(tmp_path / "plan.json"),
    ]
    assert cli_module.main(argv) in (0, 2)
    compact = capsys.readouterr().out
    assert "would run: 1" in compact
    assert "left alone: 19 task(s)" in compact
    assert "[ok]" not in compact

    assert cli_module.main([*argv, "--verbose"]) in (0, 2)
    verbose = capsys.readouterr().out
    assert "[ok]" in verbose
    assert ", ".join(str(task_id) for task_id in range(2, 21)) in verbose

    assert cli_module.main([*argv, "--json"]) in (0, 2)
    structured = json.loads(capsys.readouterr().out)
    assert cli_module.main([*argv, "--json", "--verbose"]) in (0, 2)
    assert json.loads(capsys.readouterr().out) == structured
    assert set(structured["left_alone"]) == set(task_ids[1:])


@pytest.mark.parametrize("failure", ["UNKNOWN", "transport", "partial-response"])
def test_unscoped_cli_window_holds_unavailable_github_source_only(tmp_path, capsys, monkeypatch, failure):
    from http.client import IncompleteRead

    from test_run_ready import FAKE_CONTRACT, _project

    from stagemesh.persistence import Store
    from stagemesh.task_sources import DiscoveredTask, GitHubApiIssueSource

    project = _project(tmp_path, ["local-task"], config={
        "github": {"owner": "fixture", "repo": "disposable"},
        "task_sources": [{"type": "github", "name": "work"}],
    })
    (project / ".stagemesh" / "contracts" / "101.json").write_text(json.dumps(FAKE_CONTRACT), encoding="utf-8")
    github_tasks = [DiscoveredTask("github", "101", "Update tracked inventory")]
    database = project / ".stagemesh" / "stagemesh.sqlite3"
    argv = ["--project", str(project), "run-window", "--integration", "local", "--no-pr", "--plan", "--json"]
    availability = "OK"

    def discover(_source):
        if availability == "transport":
            raise OSError("synthetic source read failure")
        if availability == "partial-response":
            raise IncompleteRead(b"", 1)
        if availability == "empty":
            return [], "OK", None
        return (github_tasks, "OK", None) if availability == "OK" else ([], availability, None)

    def sync():
        store = Store(database)
        try:
            store.migrate()
            cli_module._sync_all_sources(store, project, cli_module.load_config(project), None)
            return store.source_state("github", "101")
        finally:
            store.close()

    monkeypatch.setattr(GitHubApiIssueSource, "discover", discover)
    assert sync()["eligible"] is True
    availability = failure
    cli_module.main(argv)
    held = json.loads(capsys.readouterr().out)
    assert held["would_run"] == ["local-task"]
    assert "unavailable" in held["left_alone"]["101"]
    assert "rerun stagemesh run-window" in held["left_alone"]["101"]

    stored = sync()
    assert stored["eligible"] is True
    assert "source_unavailable" in stored
    observer = Store(database)
    try:
        assert observer.acquire_claim("101", "stale-worker") is None
        assert not observer.has_active_claim("101")
    finally:
        observer.close()
    availability = "empty"
    assert "source_unavailable" in sync()  # A successful scan only refreshes the issues it actually observes.
    availability = "OK"
    cli_module.main(argv)
    recovered = json.loads(capsys.readouterr().out)
    assert "101" in recovered["would_run"] and "101" not in recovered["left_alone"]
    assert "source_unavailable" not in sync()


def test_unscoped_window_refresh_holds_github_after_a_healthy_wave(tmp_path, monkeypatch):
    from dataclasses import replace

    from test_run_ready import FAKE_CONTRACT

    from stagemesh.config import TaskSourceConfig
    from stagemesh.task_sources import DiscoveredTask, GitHubApiIssueSource

    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["local-first", "local-next"], concurrency=1, integration_mode="local", open_prs=False,
    )
    config = replace(
        config, github=replace(config.github, owner="fixture", repo="disposable"),
        task_sources=(TaskSourceConfig(name="work", kind="github"),),
    )
    (project / ".stagemesh" / "contracts" / "101.json").write_text(json.dumps(FAKE_CONTRACT), encoding="utf-8")
    store.add_dependency("local-next", "local-first")
    scans = []
    unavailable = False

    def discover(_source):
        scans.append(unavailable)
        if unavailable:
            return [], "UNKNOWN", None
        return [DiscoveredTask("github", "101", "Cached work")], "OK", None

    def finish_first(worker, task_id):
        nonlocal unavailable
        unavailable = True
        return worker.finish_done(task_id)

    def finish_next(worker, task_id):
        assert scans.count(True) == 1
        return worker.finish_done(task_id)

    rig.behaviour["local-first"] = finish_first
    rig.behaviour["local-next"] = finish_next
    monkeypatch.setattr(GitHubApiIssueSource, "discover", discover)
    try:
        cli_module._sync_all_sources(store, project, config, None)
        assert store.source_state("github", "101")["eligible"] is True
        store.add_dependency("101", "local-first")
        report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)
        assert scans and scans[0] is False and True in scans[1:], report.stop_reason
        assert rig.runs == ["local-first", "local-next"]
        assert "unavailable" in report.not_selected["101"]
        assert store.source_state("github", "101")["eligible"] is True
        assert not store.has_active_claim("101")
    finally:
        store.close()


def test_github_outage_fences_cached_objective_without_task_row(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from stagemesh.config import TaskSourceConfig
    from stagemesh.selection_scope import parent_problem
    from stagemesh.task_sources import GitHubApiIssueSource

    store, project = make_store(tmp_path, ["local-task"])
    try:
        config = cli_module.load_config(project)
        config = replace(
            config, github=replace(config.github, owner="fixture", repo="disposable"),
            task_sources=(TaskSourceConfig(name="work", kind="github"),),
        )
        store.selection_fresh = True
        store.selection_seen = {("github", "90")}
        store.selection_config = config
        scope = SimpleNamespace(label="focus")
        store.cache_source("github", "90", {
            "state": "OPEN", "eligible": False, "labels": ["focus", "type:objective"],
            "eligibility_reason": "source objective root",
        }, "OPEN")
        assert store.get_task("90") is None and parent_problem(store, scope, "90") is None
        monkeypatch.setattr(GitHubApiIssueSource, "discover", lambda _source: ([], "UNKNOWN", None))
        cli_module._sync_all_sources(store, project, config, None)
        assert "unavailable" in parent_problem(store, scope, "90")
    finally:
        store.close()


def test_scoped_github_discovery_uses_source_publication_lock(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from stagemesh.concurrency import IntegrationLock, IntegrationLockTimeout
    from stagemesh.config import TaskSourceConfig
    from stagemesh.selection_scope import attach, refresh
    from stagemesh.task_sources import GitHubApiIssueSource

    store, project = make_store(tmp_path, ["local-task"])
    config = cli_module.load_config(project)
    config = replace(
        config, github=replace(config.github, owner="fixture", repo="disposable"),
        task_sources=(TaskSourceConfig(name="work", kind="github"),),
    )
    database = store.db_path
    checked = []

    def discover(_source):
        lock = IntegrationLock(database.with_name(database.name + ".source-sync.lock"), timeout_seconds=0.01)
        with pytest.raises(IntegrationLockTimeout), lock.hold("competing-refresh"):
            pytest.fail("another source refresh could publish during GitHub discovery")
        checked.append(True)
        return [], "OK", None

    monkeypatch.setattr(GitHubApiIssueSource, "discover", discover)
    try:
        attach(store, project, config, SimpleNamespace(label=None))
        refresh(store)
        assert checked == [True] and store.selection_fresh is True
    finally:
        store.close()


def test_scoped_first_outage_fences_another_store(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from stagemesh.config import TaskSourceConfig
    from stagemesh.persistence import Store
    from stagemesh.selection_scope import ScopeError, attach, refresh
    from stagemesh.task_sources import DiscoveredTask, GitHubApiIssueSource

    store, project = make_store(tmp_path, [])
    config = cli_module.load_config(project)
    config = replace(
        config, github=replace(config.github, owner="fixture", repo="disposable"),
        task_sources=(TaskSourceConfig(name="work", kind="github"),),
    )
    source = [DiscoveredTask("github", "101", "Cached work")]
    monkeypatch.setattr(GitHubApiIssueSource, "discover", lambda _source: (source, "OK", None))
    try:
        attach(store, project, config, SimpleNamespace(label=None))
        refresh(store)
        assert store.selection_fresh and store.source_state("github", "101")["eligible"] is True
        monkeypatch.setattr(GitHubApiIssueSource, "discover", lambda _source: ([], "UNKNOWN", None))
        with pytest.raises(ScopeError, match="cached labels"):
            refresh(store)
        assert not store.selection_fresh
        observer = Store(store.db_path)
        try:
            assert "source_unavailable" in observer.source_state("github", "101")
            assert observer.acquire_claim("101", "stale-worker") is None
            assert not observer.has_active_claim("101")
        finally:
            observer.close()
    finally:
        store.close()


def test_init_source_outage_defers_sync_and_skips_classification(tmp_path, monkeypatch, capsys):
    from test_run_ready import _project

    from stagemesh.task_sources import GitHubApiIssueSource

    project = _project(tmp_path, [], config={
        "github": {"owner": "fixture", "repo": "disposable"},
        "task_sources": [{"type": "github", "name": "work"}],
    })
    monkeypatch.setattr(GitHubApiIssueSource, "discover", lambda _source: ([], "UNKNOWN", None))

    def unexpected_classification(*_args, **_kwargs):
        pytest.fail("unavailable GitHub source must defer initialization's separate classification call")

    monkeypatch.setattr(cli_module, "classify_unlabeled_github_issues", unexpected_classification)
    assert cli_module.main(["--project", str(project), "init", "--json", "--allow-incomplete"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["task_source_sync"] == {"status": "deferred", "error_type": "github_source_unavailable"}
    assert payload["github_issue_classification"]["status"] == "source_sync_deferred"
    assert "task_source_sync" in {item["name"] for item in payload["readiness"]["blockers"]}


def test_window_source_refresh_contention_reports_a_retry_without_admission(tmp_path, monkeypatch, capsys):
    from stagemesh import task_sources
    from stagemesh.concurrency import IntegrationLock

    store, project = make_store(tmp_path, ["local-task"])
    database = store.db_path
    outer_lock = IntegrationLock(database.with_name(database.name + ".source-sync.lock"))

    def short_lock(path, *, timeout_seconds):
        return IntegrationLock(path, timeout_seconds=0.01)

    monkeypatch.setattr(task_sources, "IntegrationLock", short_lock)
    try:
        with outer_lock.hold("another-source-refresh"):
            result = cli_module.main(["--project", str(project), "run-window", "--integration", "local", "--no-pr", "--json"])
        report = json.loads(capsys.readouterr().out)
        assert result == 2 and not report["ok"] and report["would_run"] == []
        assert report["preflight"][0]["name"] == "source_refresh_busy"
        assert not store.has_active_claim("local-task")
    finally:
        store.close()


def test_conflicting_source_publication_refuses_window_admission(tmp_path, capsys):
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["10", "local-work"])
    try:
        # Both sources claim the same task ID. A rolled-back publication cannot
        # authorize delivery from the old cache or from a partial new snapshot.
        with store.conn:
            store.conn.execute("UPDATE tasks SET source='github' WHERE id='10'")
        report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)
        assert not report.ok and not rig.runs
        assert report.stop_reason.startswith("source_refresh_incomplete:")
        assert "no new work admitted" in report.stop_reason
        assert not store.has_active_claim("local-work")

        result = cli_module.main(["--project", str(project), "run-window", "--integration", "local", "--no-pr", "--json"])
        payload = json.loads(capsys.readouterr().out)
        assert result == 2 and not payload["ok"] and payload["would_run"] == []
        assert payload["preflight"][0]["name"] == "source_refresh_incomplete"
        assert not store.has_active_claim("local-work")
    finally:
        store.close()


def test_selection_picks_only_runnable_tasks_and_never_blocked_parked_or_claimed_ones(tmp_path: Path) -> None:
    store, _project = make_store(tmp_path, ["10", "2", "T-blocked", "T-parked", "T-claimed", "T-done"])
    store.advance_task("T-done", Stage.DONE)
    store.block_task("T-blocked")
    with store.conn:  # fixture tasks are local; make this one GitHub-sourced so the upstream-eligibility rule applies to it
        store.conn.execute("UPDATE tasks SET source='github', source_id='T-parked' WHERE id='T-parked'")
    store.cache_source("github", "T-parked", {"state": "OPEN", "eligible": False}, "OPEN")  # open upstream, not runnable
    store.start_execution(task_id="T-claimed", claim_id=None, kind=ExecutionKind.VALIDATION)

    picked, skipped = rw.select_tasks(store, attempted=set(), limit=10)

    assert picked == ["2", "10"]  # numeric order: oldest first
    assert "blocked with no recorded cause" in skipped["T-blocked"]
    assert "T-done" not in skipped
    assert "outside the configured task-source policy" in skipped["T-parked"]
    assert "next: inspect its labels" in skipped["T-parked"]
    assert "T-claimed" in skipped
    assert rw.select_tasks(store, attempted={"2"}, limit=1)[0] == ["10"]  # a task attempted this window is not retried
    _, named = rw.select_tasks(store, attempted=set(), limit=10, only=["T-blocked", "T-nope"])
    assert "not picked automatically" in named["T-blocked"] and named["T-nope"] == "no such task"


def test_selection_never_admits_internal_provider_acceptance_record(tmp_path: Path) -> None:
    store, _project = make_store(tmp_path, [])
    task_id = store.upsert_task(
        "provider acceptance", source="provider-acceptance", source_id="provider-acceptance"
    )

    picked, skipped = rw.select_tasks(store, attempted=set(), limit=10)

    assert picked == []
    assert skipped == {task_id: "internal provider acceptance record"}


def test_named_ineligible_github_issue_reports_source_reason(tmp_path: Path) -> None:
    store, _project = make_store(tmp_path, [])
    store.cache_source(
        "github",
        "298",
        {"state": "OPEN", "eligible": False, "eligibility_reason": "blocked by label: stagemesh:deferred"},
        "OPEN",
    )

    picked, skipped = rw.select_tasks(store, attempted=set(), limit=1, only=["298"])

    assert picked == []
    assert skipped == {"298": "GitHub issue is not runnable: blocked by label: stagemesh:deferred"}


def test_window_explains_missing_github_label_and_the_next_action(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["9", "10"])
    (project / ".stagemesh" / "backlog.json").unlink()
    for task_id in ("9", "10"):
        with store.conn:
            store.conn.execute(
                "UPDATE tasks SET source='github', source_id=?, status='BLOCKED' WHERE id=?",
                (task_id, task_id),
            )
        store.cache_source(
            "github",
            task_id,
            {
                "state": "OPEN",
                "eligible": False,
                "eligibility_reason": "missing required label(s): stagemesh:ready",
            },
            "OPEN",
        )

    report = rw.run_window(
        store,
        project,
        config,
        options,
        hooks,
        base_ref="refs/heads/main",
        staging_ref="refs/heads/wave/staging",
        **kwargs,
    )

    rendered = rw.format_window_report(report)
    assert report.ok and rig.runs == []
    assert "9, 10 (GitHub issue is open but missing required label(s): stagemesh:ready" in rendered
    assert "add stagemesh:ready after confirming the issue is executable" in rendered
    assert report.next_command.startswith("add stagemesh:ready")
    assert "nothing to do: no eligible work left" not in rendered


@pytest.mark.parametrize(
    ("state", "reason", "expected"),
    [
        ({}, "source synchronization incomplete", "rerun stagemesh init"),
        ({}, "source closed", "GitHub issue is closed"),
        ({"eligibility_reason": "has excluded label(s): wontfix"}, "source no longer eligible", "remove the excluded label"),
        ({"eligibility_reason": "blocked by label: stagemesh:deferred"}, "source no longer eligible", "remove the blocking label"),
        ({"eligibility_reason": "source objective root"}, "source no longer eligible", "create or select executable child issues"),
        (
            {"eligibility_reason": "source validation failed: unknown dependency issue(s): #404"},
            "source no longer eligible",
            "correct its labels or dependencies",
        ),
        ({}, "source no longer eligible", "inspect its labels and the task-source selector"),
    ],
)
def test_source_refusal_guidance_covers_each_admission_condition(
    state: dict[str, object], reason: str, expected: str
) -> None:
    assert expected in rw._actionable_source_reason(state, reason)


def test_closed_source_does_not_distract_from_an_actionable_issue(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["9", "10"])
    (project / ".stagemesh" / "backlog.json").unlink()
    states = {
        "9": {"state": "OPEN", "eligible": False, "eligibility_reason": "missing required label(s): stagemesh:ready"},
        "10": {"state": "CLOSED", "eligible": False},
    }
    for task_id, state in states.items():
        with store.conn:
            store.conn.execute(
                "UPDATE tasks SET source='github', source_id=?, status='BLOCKED' WHERE id=?",
                (task_id, task_id),
            )
        store.cache_source("github", task_id, state, str(state["state"]))

    report = rw.run_window(
        store,
        project,
        config,
        options,
        hooks,
        base_ref="refs/heads/main",
        staging_ref="refs/heads/wave/staging",
        **kwargs,
    )

    rendered = rw.format_window_report(report)
    assert report.ok and rig.runs == []
    assert "9 (GitHub issue is open but missing required label" in rendered
    assert "10 (GitHub issue is closed" in rendered
    assert report.next_command.startswith("add stagemesh:ready")
    assert "reopen" not in rendered


def test_closed_spec_does_not_mask_source_contract_block(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["137", "205"])
    (project / ".stagemesh" / "backlog.json").unlink()
    states = {
        "137": {
            "state": "CLOSED",
            "eligible": False,
            "objective": "StageMesh status: BLOCKED - old authorization request",
        },
        "205": {
            "state": "OPEN",
            "eligible": False,
            "objective": "StageMesh status: BLOCKED - implementation authorization is required.\nOther details.",
            "eligibility_reason": "source contract declares BLOCKED",
        },
    }
    for task_id, state in states.items():
        with store.conn:
            store.conn.execute(
                "UPDATE tasks SET source='github', source_id=? WHERE id=?",
                (task_id, task_id),
            )
        store.cache_source("github", task_id, state, str(state["state"]))

    report = rw.run_window(
        store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs,
    )

    assert not rig.runs
    assert report.not_selected["137"] == "GitHub issue is closed"
    assert "implementation authorization is required" in report.not_selected["205"]
    assert "Other details" not in report.not_selected["205"]
    assert "205 are held by their GitHub issue contracts" in report.next_command
    assert "reopen" not in rw.format_window_report(report)


def _overlapping_prefix(project: Path, *, files: bool = False) -> None:
    for task_id in ("2", "3", "5"):
        path = project / ".stagemesh/contracts" / f"{task_id}.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        if files:
            payload["protected_files"] = ["web/shared.py"]
        else:
            payload["exclusive_resources"] = ["shared-browser-validation"]
        path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("files", [False, True])
def test_selection_looks_past_conflicts_to_fill_five_slots(tmp_path: Path, files: bool) -> None:
    store, project = make_store(tmp_path, [str(n) for n in range(1, 8)])
    _overlapping_prefix(project, files=files)
    picked, deferred = rw.select_tasks(store, attempted=set(), limit=5, project=project, compatible_with=[])
    assert picked == ["1", "2", "4", "6", "7"]
    assert all("conflicts with task 2" in deferred[t] for t in ("3", "5"))
    # Inventory/plan callers retain their original all-eligible selection.
    assert rw.select_tasks(store, attempted=set(), limit=5, project=project)[0] == ["1", "2", "3", "4", "5"]
    assert all(store.get_task(t)["status"] == "OPEN" for t in ("3", "5"))


def test_selection_reserves_continuation_resources_without_wasting_slots(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, [str(n) for n in range(1, 8)])
    _overlapping_prefix(project)
    picked, deferred = rw.select_tasks(
        store, attempted={"1", "2"}, only=["3", "4", "5", "6"], limit=2,
        project=project, compatible_with=["2"],
    )
    assert picked == ["4", "6"]
    assert all("conflicts with task 2" in deferred[t] for t in ("3", "5"))


def test_window_materializes_plannable_contract_before_conflict_selection(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["9"])
    contract = project / ".stagemesh/contracts/9.json"
    contract.unlink()
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    report = rw.run_window(
        store,
        project,
        config,
        options,
        hooks,
        base_ref="refs/heads/main",
        staging_ref="refs/heads/wave/staging",
        **kwargs,
    )

    assert report.ok and rig.runs == ["9"]
    assert contract.is_file()
    generated = [row for row in store.audit_events() if row["event_type"] == "contract.auto_generated"]
    assert any(json.loads(row["payload"])["task_id"] == "9" for row in generated)
    assert "9" not in report.not_selected


def test_selection_preview_does_not_materialize_plannable_contract(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["9"])
    contract = project / ".stagemesh/contracts/9.json"
    contract.unlink()
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    picked, skipped = rw.select_tasks(store, attempted=set(), limit=1, project=project)

    assert picked == ["9"] and skipped == {}
    assert not contract.exists()
    assert all(row["event_type"] != "contract.auto_generated" for row in store.audit_events())


@pytest.mark.parametrize("automatic", [False, True])
def test_window_starts_five_compatible_workers_and_later_runs_deferred_tasks(tmp_path: Path, automatic: bool) -> None:
    import threading

    ids = [str(n) for n in range(1, 8)]
    first = {"1", "2", "4", "6", "7"}
    barrier = threading.Barrier(5)
    active = set()
    overlaps = []
    lock = threading.Lock()

    def work(rig, task_id):
        with lock:
            if task_id in {"2", "3", "5"} and active & {"2", "3", "5"}:
                overlaps.append(task_id)
            active.add(task_id)
        try:
            if task_id in first:
                barrier.wait(timeout=10)
            return rig.finish_done(task_id)
        finally:
            # A failed worker has exited too; retain its actual error in the report.
            with lock:
                active.remove(task_id)

    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ids, {t: work for t in ids}, concurrency=5, max_tasks=7,
        auto_merge_ff=automatic, required_checks=("web",),
    )
    _overlapping_prefix(project)
    landed = []

    def land(record, deadline):
        assert not active  # Landing remains serialized after all batch workers exit.
        landed.append(record.task_id)
        return {"merged": True, "candidate_sha": record.integrated_candidate}

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main",
                           merge_pr=land if automatic else None, **kwargs)
    # A string avoids pytest's truncated dictionary representation hiding the worker error.
    details = json.dumps({
        "stop_reason": report.stop_reason,
        "tasks": [{"task_id": t.task_id, "outcome": t.outcome, "stop_reason": t.stop_reason,
                   "reason": _brief_text(t.reason)} for t in report.tasks[:10]],
    })
    assert report.ok, details
    assert all(t.outcome == "done" for t in report.tasks), details
    assert set(rig.runs[:5]) == first
    assert set(rig.runs) == set(ids)
    assert not overlaps and not active
    assert all(t not in report.not_selected for t in ("3", "5"))
    assert not automatic or set(landed) == set(ids)


# --- the happy path --------------------------------------------------------------------------------------------------------------


def test_a_window_runs_eligible_tasks_opens_prs_and_reports_everything(tmp_path: Path) -> None:
    report, store, rig, options = go(tmp_path, ["1", "2"], concurrency=2)

    assert report.ok and report.exit_code == 0 and not report.refused and not report.stopped_early
    assert sorted(rig.runs) == ["1", "2"] and report.counts() == {"done": 2}
    assert [t.landing for t in report.tasks] == ["pr_opened", "pr_opened"] and rig.prs == ["1", "2"]
    assert report.options.integration_mode == "pr" and report.next_command.startswith("review and merge the open wave PRs")
    assert not store.has_active_claim("1") and list(store.running_executions()) == []
    data = json.loads(options.report_path.read_text(encoding="utf-8"))
    assert data["window_id"] == report.window_id and data["counts"] == {"done": 2} and data["readiness"]["ledger"]["done"] == 2
    window_entry = last_window(store)
    assert window_entry["state"] == "finished" and window_entry["ok"] is True and len(window_entry["prs"]) == 2
    text = rw.format_window_report(report)
    for needle in ("run window", "preflight:", "what ran: 2 task(s)", "provider health:", "ledger:", "left behind: 0 running", "next:"):
        assert needle in text


def test_compact_report_keeps_actionable_stops_and_retains_full_diagnostics(tmp_path: Path) -> None:
    report, _, _, options = go(tmp_path, ["1"])
    report.preflight.extend([
        rw.Check("review", False, "independent review unavailable", fatal=False, fix="stagemesh capacity"),
        rw.Check("runtime", True, "installed CLI is stale (allowed by --allow-stale-runtime)",
                 fix="refresh the installed CLI"),
    ])
    report.not_selected = {
        **{str(task_id): f"source contract declares BLOCKED - dependency {task_id}" for task_id in range(3, 153)},
        "2": "revise the frozen plan; next: read the approved spec",
    }
    report_data = report.to_dict()
    saved_report = options.report_path.read_bytes()

    output = rw.format_window_report(report, verbose=False)

    assert f"report: {options.report_path}" in output
    assert "what ran: 1 task(s)" in output and "PR opened" in output
    assert "[warn] review: independent review unavailable" in output
    assert "[warn] runtime: installed CLI is stale" in output
    assert "fix: stagemesh capacity" in output and "next:" in output
    assert "left alone: 151 task(s)" in output and "read the approved spec" in output
    assert "dependency 152" not in output and len(output.splitlines()) < 22
    for detail in ("[ok]", "bounded work", "provider health:", "ledger:", "left behind:"):
        assert detail not in output
    verbose = rw.format_window_report(report, verbose=True)
    assert "dependency 152" in verbose and "bounded work" in verbose
    assert report.to_dict() == report_data
    assert options.report_path.read_bytes() == saved_report


def test_compact_report_surfaces_only_selected_scope_human_decisions() -> None:
    report = rw.WindowReport("fixture", rw.WindowOptions())
    report.not_selected = {"7": "BLOCKED_HUMAN_DECISION: Which behavior wins in shared.txt?"}
    report.readiness = {"needs_decision": [
        {"task_id": "7", "title": "Choose behavior"},
        {"task_id": "88", "title": "Outside the selected scope"},
    ]}
    report.next_command = rw.next_command(report)

    compact = rw.format_window_report(report, verbose=False)
    assert "ended: selected work needs an operator decision" in compact
    assert "7: BLOCKED_HUMAN_DECISION: Which behavior wins in shared.txt?" in compact
    assert "next: stagemesh doctor  # tasks 7 need a design decision" in compact
    assert "nothing to do" not in compact
    assert "Outside the selected scope" not in compact
    assert "88 Outside the selected scope" in rw.format_window_report(report, verbose=True)
    assert report.to_dict()["readiness"]["needs_decision"] == report.readiness["needs_decision"]


@pytest.mark.parametrize("reason", [
    "source contract declares BLOCKED",
    "blocked with no recorded cause",
    "BLOCKED_EXTERNAL_DEPENDENCY: waiting for evidence",
])
def test_compact_report_bounds_generated_next_action_lists(reason: str) -> None:
    report = rw.WindowReport("fixture", rw.WindowOptions())
    report.not_selected = {str(task_id): reason for task_id in range(1, 152)}
    report.next_command = rw.next_command(report)

    compact = rw.format_window_report(report, verbose=False)
    next_line = compact.splitlines()[-1]
    assert next_line.startswith("next:")
    assert "1, 2, 3, 4, 5, 6, 7, 8, ... (+143 more)" in next_line
    assert ", 151" not in next_line
    assert "use --verbose or --json" in compact
    assert ", 151" in rw.format_window_report(report, verbose=True).splitlines()[-1]
    assert report.to_dict()["next_command"] == report.next_command


def test_window_report_includes_bounded_task_capability_evidence(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"])
    contract_path = project / ".stagemesh" / "contracts" / "1.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["capability_refs"] = ["domain-review"]
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    store.conn.execute("DELETE FROM task_contracts WHERE task_id='1'")
    store.conn.execute("DELETE FROM task_capability_policies WHERE task_id='1'")
    store.conn.commit()  # let admission freeze the modified fixture contract
    skill = project / "agent-skills" / "domain-review" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# Domain review\n", encoding="utf-8")
    (project / ".stagemesh" / "capabilities.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "skill_evidence_mode": "observed-load-required",
                "capabilities": [
                    {
                        "id": "domain-review",
                        "kind": "skill",
                        "source": "agent-skills/domain-review/SKILL.md",
                        "enabled": True,
                        "providers": ["codex"],
                        "stages": ["IMPLEMENT"],
                        "permissions": ["workspace-read"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bind_task_contract(store, project, "1", str(store.task_baseline("1")))

    def observed(rig: Rig, task_id: str) -> RunResult:
        worker = rig.worker_store()
        try:
            worker.add_audit_event(
                "capability.attached",
                {
                    "task_id": task_id,
                    "provider": "codex",
                    "stage": "IMPLEMENT",
                    "capability_id": "domain-review",
                    "raw_prompt": "must not appear",
                },
            )
            worker.add_audit_event(
                "capability.loaded",
                {
                    "task_id": task_id,
                    "provider": "codex",
                    "stage": "IMPLEMENT",
                    "capability_id": "domain-review",
                },
            )
        finally:
            worker.close()
        return rig.finish_done(task_id)

    rig.behaviour["1"] = observed
    report = rw.run_window(
        store,
        project,
        config,
        options,
        hooks,
        base_ref="refs/heads/main",
        staging_ref="refs/heads/wave/staging",
        **kwargs,
    )

    capability_report = report.capability_usage["1"]
    assert capability_report["requested"] == ["domain-review"]
    assert capability_report["skill_evidence_mode"] == "observed-load-required"
    assert capability_report["policy_binding"]["state"] == "verified"
    (row,) = capability_report["capabilities"]
    assert row["registered"] is True and row["requested"] is True
    assert row["usage"]["status"] == "loaded"
    written = json.loads(options.report_path.read_text(encoding="utf-8"))
    assert written["tasks"][0]["capabilities"] == capability_report
    assert "raw_prompt" not in json.dumps(written["tasks"][0]["capabilities"])
    assert (
        "capabilities: 1 requested; 1 observed; policy=observed-load-required; binding=verified"
        in rw.format_window_report(report)
    )


def test_window_report_marks_corrupt_capability_registry_unavailable(tmp_path: Path) -> None:
    store, project, _rig, hooks, options, config, kwargs = window(tmp_path, ["1"])
    (project / ".stagemesh" / "capabilities.json").write_text(
        "{not-json", encoding="utf-8"
    )

    report = rw.run_window(
        store,
        project,
        config,
        options,
        hooks,
        base_ref="refs/heads/main",
        staging_ref="refs/heads/wave/staging",
        **kwargs,
    )

    capability_report = report.capability_usage["1"]
    assert capability_report["status"] == "unavailable"
    assert "cannot load .stagemesh/capabilities.json" in capability_report["reason"]
    assert "capabilities: unavailable" in rw.format_window_report(report)


def test_window_report_projects_only_current_bounded_tool_failure_evidence(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"])
    historical = store.add_audit_event(
        TOOL_FAILURE_EVENT,
        {
            "task_id": "1",
            "execution_id": "old-execution",
            "evidence": {
                "kind": "missing_tool",
                "command": {"executable": "old", "text": "old"},
                "status": "exit 127",
                "next_action": "Old action must not appear.",
            },
        },
    )
    store.conn.execute("UPDATE audit_events SET created_at=0 WHERE id=?", (historical,))
    store.conn.commit()

    def permission_failure(rig: Rig, task_id: str) -> RunResult:
        worker = rig.worker_store()
        try:
            worker.add_audit_event(
                TOOL_FAILURE_EVENT,
                {
                    "task_id": task_id,
                    "execution_id": "current-execution",
                    "evidence": {
                        "kind": "permission",
                        "command": {"executable": "runner", "text": "runner --password=window-secret"},
                        "cwd": str(project),
                        "status": "exit 1",
                        "excerpt": "EACCES: permission denied; token=window-secret",
                        "next_action": "Grant the workspace permission explicitly.",
                        "recovery": {"action": "stop", "operator_action": "Grant permission."},
                    },
                },
            )
            worker.add_audit_event(TOOL_FAILURE_EVENT, {"task_id": task_id, "evidence": []})
        finally:
            worker.close()
        return RunResult("CURRENT_PROBLEM", "tool execution failed")

    rig.behaviour["1"] = permission_failure
    report = rw.run_window(
        store,
        project,
        config,
        options,
        hooks,
        base_ref="refs/heads/main",
        staging_ref="refs/heads/wave/staging",
        **kwargs,
    )

    failure = report.tasks[0].tool_failure
    assert failure == {
        "at": failure["at"],
        "execution_id": "current-execution",
        "kind": "permission",
        "command": {"executable": "runner", "text": "runner --password=[redacted]"},
        "cwd": str(project),
        "status": "exit 1",
        "excerpt": "EACCES: permission denied; token=[redacted]",
        "next_action": "Grant the workspace permission explicitly.",
        "recovery": {"action": "stop", "operator_action": "Grant permission."},
    }
    written = json.loads(options.report_path.read_text(encoding="utf-8"))
    assert written["tasks"][0]["tool_failure"] == failure
    rendered = rw.format_window_report(report)
    assert "tool failure: permission (exit 1); next: Grant the workspace permission explicitly." in rendered
    assert "Old action must not appear" not in rendered
    assert "window-secret" not in json.dumps(written)


def test_an_empty_backlog_is_a_clean_window_with_nothing_to_do(tmp_path: Path) -> None:
    report, _store, rig, _ = go(tmp_path, [])

    assert report.ok and rig.runs == [] and report.selected == []
    assert report.readiness["window"]["state"] == "finished"
    assert not any("started, never finished" in item for item in report.readiness["attention"])
    assert report.next_command == "nothing to do: no eligible work left"
    assert "ended: no eligible work left" in rw.format_window_report(report)


def test_the_task_limit_bounds_a_window(tmp_path: Path) -> None:
    report, _store, rig, _ = go(tmp_path, ["1", "2", "3", "4"], max_tasks=2, concurrency=1)

    assert len(rig.runs) == 2 and report.task_limit_reached and report.ok


def test_the_time_budget_stops_cleanly_and_leaves_the_rest_for_the_next_window(tmp_path: Path) -> None:
    clock = Clock()

    def slow(rig: Rig, task_id: str) -> RunResult:
        clock.now += 3600  # each task "takes" an hour
        return rig.finish_done(task_id)

    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1", "2", "3", "4"], {t: slow for t in "1234"}, duration_seconds=5400, concurrency=1)
    kwargs["clock"] = clock

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", staging_ref="refs/heads/wave/staging", **kwargs)

    assert report.time_limit_reached and report.ok and not report.stopped_early
    assert rig.runs == ["1", "2"]  # the second started inside the budget; the next batch was never picked
    assert store.get_task("3")["status"] == "OPEN" and store.get_task("4")["status"] == "OPEN"  # untouched, ready for the next window
    assert not store.has_active_claim("1") and list(store.running_executions()) == []
    assert "ended: time budget reached (clean stop)" in rw.format_window_report(report)


def test_a_task_waiting_inside_the_batch_when_the_budget_ends_is_not_started(tmp_path: Path) -> None:
    clock = Clock()

    def slow(rig: Rig, task_id: str) -> RunResult:
        clock.now += 3600
        return rig.finish_done(task_id)

    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1", "2"], {t: slow for t in "12"}, duration_seconds=1800, concurrency=1)
    kwargs["clock"] = clock

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", staging_ref="refs/heads/wave/staging", **kwargs)

    assert rig.runs == ["1"] and report.time_limit_reached and report.ok
    waiting = next(t for t in report.tasks if t.task_id == "2")
    assert waiting.outcome == "not_started" and "time budget reached" in waiting.reason


# --- stop rules ------------------------------------------------------------------------------------------------------------------


def test_a_new_orphan_event_stops_the_window(tmp_path: Path) -> None:
    from stagemesh.audit import record_audit

    def orphan(rig: Rig, task_id: str) -> RunResult:
        worker = rig.worker_store()
        try:
            record_audit(worker, ORPHAN_EVENT, {"task_id": task_id})
        finally:
            worker.close()
        return rig.finish_done(task_id)

    report, _s, rig, _ = go(tmp_path, ["1", "2", "3"], {"1": orphan}, concurrency=1)

    assert not report.ok and report.exit_code == 1 and "orphan" in report.stop_reason and rig.runs == ["1"]
    assert "doctor" in report.next_command


def test_the_same_infrastructure_failure_on_two_tasks_stops_the_window(tmp_path: Path) -> None:
    fail = RunResult("CURRENT_PROBLEM", "health has current problems: stale_running_executions")

    report, _s, rig, _ = go(tmp_path, ["1", "2", "3", "4"], {"1": fail, "2": fail}, concurrency=1)

    assert not report.ok and "shared infrastructure failure on tasks 1, 2" in report.stop_reason and rig.runs == ["1", "2"]


def test_one_infrastructure_failure_cannot_report_a_successful_window(tmp_path: Path) -> None:
    fail = RunResult("RUNNER_CRASH", "no implementation provider is available", 3)

    report, _s, rig, _ = go(tmp_path, ["1"], {"1": fail}, concurrency=1)

    assert rig.runs == ["1"]
    assert report.counts() == {"infrastructure_failure": 1}
    assert report.ok is False and report.exit_code == rw.EXIT_STOPPED
    assert rw.format_window_report(report).splitlines()[0].startswith(f"run window {report.window_id}: STOPPED")


def test_local_main_moving_in_pr_mode_stops_the_window(tmp_path: Path) -> None:
    tips = iter(["a" * 40, "b" * 40, "b" * 40, "b" * 40])  # before the window, then after task 1

    def edit(hooks, rig, store) -> None:
        hooks.main_sha = lambda: next(tips)

    report, _s, rig, _ = go(tmp_path, ["1", "2", "3"], hooks_edit=edit, concurrency=1)

    assert not report.ok and "local main moved in PR mode" in report.stop_reason and rig.runs == ["1"]


def test_an_execution_left_running_after_its_runner_exits_stops_the_window(tmp_path: Path) -> None:
    def leak(rig: Rig, task_id: str) -> RunResult:
        worker = rig.worker_store()
        try:
            worker.start_execution(task_id=task_id, claim_id=None, kind=ExecutionKind.VALIDATION)  # a provider process that never finished
        finally:
            worker.close()
        return rig.finish_done(task_id)

    def edit(hooks, rig, store) -> None:
        from stagemesh.survivor_wave import store_leftover

        hooks.leftover = store_leftover(store)

    report, _store, rig, _ = go(tmp_path, ["1", "2"], {"1": leak}, hooks_edit=edit, concurrency=1)

    assert not report.ok and "provider process cleanup failure: task 1 still has 1 RUNNING execution" in report.stop_reason
    assert rig.runs == ["1"] and report.tasks[0].outcome == "infrastructure_failure"


def test_a_stale_installed_runtime_refuses_to_start_unless_explicitly_allowed(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"])
    kwargs["runtime"] = STALE

    refused = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)

    assert refused.refused and refused.exit_code == 2 and rig.runs == []
    assert "installed CLI is stale: it lacks run-window" in refused.stop_reason and refused.next_command == "python bootstrap"
    assert last_window(store)["state"] == "refused"

    options.allow_stale_runtime = True
    allowed = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)
    assert not allowed.refused and rig.runs == ["1"]
    assert any("allowed by --allow-stale-runtime" in c.detail for c in allowed.preflight)


def test_a_damaged_ledger_refuses_to_start(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"])

    class Conn:
        def __init__(self, real) -> None:
            self.real = real

        def __enter__(self):
            self.real.__enter__()
            return self

        def __exit__(self, exc_type, exc, traceback):
            return self.real.__exit__(exc_type, exc, traceback)

        def execute(self, sql, *args):
            if sql.startswith("PRAGMA quick_check"):
                return self.real.execute("SELECT 'database disk image is malformed'")
            return self.real.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.real, name)

    store.conn = Conn(store.conn)

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)

    assert report.refused and "ledger integrity check failed: database disk image is malformed" in report.stop_reason and rig.runs == []
    assert "do not edit it by hand" in report.preflight[1].fix


def test_an_unwritable_report_path_refuses_to_start_and_a_report_lost_mid_run_is_a_distinct_exit(tmp_path: Path) -> None:
    blocker = tmp_path / "afile"
    blocker.write_text("x", encoding="utf-8")
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"])
    options.report_path = blocker / "sub" / "window.json"  # a "directory" that is a file

    refused = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)
    assert refused.refused and "cannot write the report" in refused.stop_reason and rig.runs == []

    target = tmp_path / "rep" / "window.json"

    def vanish(rig: Rig, task_id: str) -> RunResult:
        target.unlink()
        target.mkdir()  # the report path becomes a directory while the window runs
        return rig.finish_done(task_id)

    report, _s, _rig, _ = go(tmp_path / "second", ["1"], {"1": vanish}, hooks_edit=None)
    del report  # the helper uses its own report path; exercise the mid-run loss directly below

    store2, project2, _rig2, hooks2, options2, config2, kwargs2 = window(tmp_path / "third", ["1"], {"1": vanish})
    options2.report_path = target
    lost = rw.run_window(store2, project2, config2, options2, hooks2, base_ref="refs/heads/main", **kwargs2)
    assert lost.exit_code == 3 and "cannot write the report" in lost.report_error and not lost.ok
    assert "REPORT ERROR" in rw.format_window_report(lost)


def test_a_provider_setup_that_cannot_review_independently_refuses_to_start(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"])
    seen: dict = {}

    def no_review(store, config, strict_live):
        seen["strict_live"] = strict_live
        return rw.Check("providers", False, "independent review is required but cannot be satisfied", fix="stagemesh capacity")

    kwargs["provider_check"] = no_review
    options.strict_live = True

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)

    assert report.refused and rig.runs == [] and seen["strict_live"] is True and report.next_command == "stagemesh capacity"


@pytest.mark.parametrize("paused", [False, True])
def test_only_temporary_provider_capacity_allows_retained_validation(tmp_path: Path, paused: bool) -> None:
    import time

    from stagemesh.provider_pause import set_provider_paused

    def validate(rig: Rig, task_id: str) -> RunResult:
        worker = rig.worker_store()
        try:
            worker.advance_task(task_id, Stage.REVIEW)
        finally:
            worker.close()
        return RunResult("WAITING_FOR_CAPACITY")

    store, project, rig, hooks, options, _, kwargs = window(
        tmp_path, ["1", "2", "3"], {"2": validate}, integration_mode="local",
    )
    hooks.run_retained_stage = hooks.run_task
    hooks.run_task = lambda *_: pytest.fail("ordinary child launched during a capacity hold")
    with store.conn:
        candidate = GitFacts(project).resolve("HEAD")
        bind_task_contract(store, project, "2", store.task_baseline("2"))
        store.add_candidate("2", candidate, "builder", True)
        store.advance_task("2", Stage.VALIDATE)
        store.add_candidate("3", candidate, "builder", True)
        store.advance_task("3", Stage.REVIEW)
    config_path = project / ".stagemesh" / "config.json"
    config_path.write_text(json.dumps({
        "providers": {
            "builder": {"command": f'"{sys.executable}" -c "pass" builder', "capabilities": ["IMPLEMENT"]},
            "reviewer": {"command": f'"{sys.executable}" -c "pass" reviewer', "capabilities": ["REVIEW"]},
        },
        "authorization": {"unattended_providers": ["builder", "reviewer"]},
        "routing": {"require_independent_review": True},
    }), encoding="utf-8")
    for provider, stage in (("builder", "IMPLEMENT"), ("reviewer", "REVIEW")):
        store.add_audit_event("provider.failure", {
            "provider": provider, "stage": stage, "reason": "quota_rate_limit", "retry_at": time.time() + 3600,
        })
    if paused:
        set_provider_paused(store, "reviewer", {"builder", "reviewer"}, paused=True)
    kwargs["provider_check"] = rw.provider_pool_check
    options.open_prs = False
    try:
        config = cli_module.load_config(project)
        plan_checks = [rw.provider_pool_check(store, config, strict_live=False)]
        retained_only = rw.allow_retained_stages(store, project, options, plan_checks)
        assert retained_only == (not paused)
        if retained_only:
            planned, _ = rw.planned_selection(store, options, project, retained_stage_only=True)
            assert planned == ["2"]
            expired = rw.replace(plan_checks[0], fatal=True, provider_retry_at=time.time() - 1)
            assert not rw.allow_retained_stages(store, project, options, [expired])
        report = rw.run_window(store, project, config, options, hooks,
                               base_ref="refs/heads/main", **kwargs)
        provider_check = next(check for check in report.preflight if check.name == "providers")
        assert provider_check.provider_readiness == ("blocked" if paused else "temporary_capacity")
        assert report.refused == paused
        assert rig.runs == ([] if paused else ["2"])
        assert store.get_task("2")["stage"] == (Stage.VALIDATE if paused else Stage.REVIEW)
        assert report.next_command == "stagemesh capacity"
    finally:
        store.close()


def test_real_run_window_preflight_requires_project_provider_authorization(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, [])
    config_path = project / ".stagemesh" / "config.json"
    payload = {
        "providers": {
            "local-agent": {
                "command": f'"{sys.executable}"',
                "capabilities": ["IMPLEMENT", "REVIEW"],
            }
        },
        "routing": {"require_independent_review": False},
    }
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    refused = rw.provider_pool_check(store, cli_module.load_config(project), strict_live=False)

    assert refused.ok is False
    assert "not_authorized" in refused.detail
    assert "no explicit unattended provider allowlist" in refused.detail

    payload["authorization"] = {"unattended_providers": ["local-agent"]}
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    ready = rw.provider_pool_check(store, cli_module.load_config(project), strict_live=False)

    assert ready.ok is True


@pytest.mark.parametrize(("scenario", "expected"), [
    ("both cooling", "temporary_capacity"),
    ("reviewer ready", "temporary_capacity"),
    ("builder ready", "temporary_capacity"),
    ("fallback pair", "temporary_capacity"),
    ("same command", "blocked"),
    ("denied", "blocked"),
    ("paused", "blocked"),
    ("missing executable", "blocked"),
    ("auth failure", "blocked"),
    ("invalid live receipt", "blocked"),
    ("no implementation pool", "blocked"),
    ("live capacity only", "temporary_capacity"),
    ("live capacity later", "temporary_capacity"),
    ("durable capacity later", "temporary_capacity"),
    ("smoke timeout on another stage", "temporary_capacity"),
    ("smoke auth block on another stage", "blocked"),
    ("untrusted live capacity", "blocked"),
    ("strict live expiry", "blocked"),
    ("strict live ready peer expires", "blocked"),
    ("strict live survives", "temporary_capacity"),
])
def test_provider_preflight_types_only_recorded_capacity_with_a_distinct_pair(tmp_path, scenario, expected):
    import time

    from stagemesh.domain import ExecutionStatus
    from stagemesh.provider_acceptance import LiveProviderSmokeResult, provider_command_fingerprint
    from stagemesh.provider_cooldown import DEFAULT_QUOTA_COOLDOWN_SECONDS
    from stagemesh.provider_pause import set_provider_paused
    from stagemesh.providers import adapters_from_config

    store, project, rig, hooks, options, _, kwargs = window(tmp_path, ["1"], integration_mode="local")
    commands = {
        "builder": f'"{sys.executable}" -c "pass" builder',
        "reviewer": f'"{sys.executable}" -c "pass" reviewer',
    }
    if scenario == "same command":
        commands["reviewer"] = commands["builder"]
    if scenario == "missing executable":
        commands["reviewer"] = f'"{tmp_path / "missing-provider"}"'
    providers = {
        name: {"command": commands[name], "capabilities": [stage]}
        for name, stage in (("builder", "IMPLEMENT"), ("reviewer", "REVIEW"))
        if scenario != "no implementation pool" or name != "builder"
    }
    if scenario == "fallback pair":
        providers["alias"] = {"command": commands["builder"], "capabilities": ["REVIEW"]}
    strict_ttl = {"strict live expiry": 60, "strict live ready peer expires": 10000}.get(scenario, 86400)
    config_path = project / ".stagemesh" / "config.json"
    config_path.write_text(json.dumps({
        "providers": providers,
        "authorization": {"unattended_providers": [name for name in providers if scenario != "denied" or name != "reviewer"]},
        "routing": {"require_independent_review": True, "live_acceptance_ttl_seconds": strict_ttl},
    }), encoding="utf-8")
    config = cli_module.load_config(project)
    now = time.time()
    builder_retry_at, reviewer_retry_at = now + 3600, now + 7200
    live_retry_at = now + DEFAULT_QUOTA_COOLDOWN_SECONDS
    timeout_retry_at = live_retry_at + 3600
    if scenario == "durable capacity later":
        reviewer_retry_at = timeout_retry_at
    for provider, stage, retry_at in (("builder", "IMPLEMENT", builder_retry_at), ("reviewer", "REVIEW", reviewer_retry_at)):
        if scenario == "live capacity only":
            continue
        if (provider, scenario) not in {
            ("builder", "builder ready"), ("reviewer", "reviewer ready"), ("builder", "strict live ready peer expires"),
        }:
            store.add_audit_event("provider.failure", {"provider": provider, "stage": stage, "reason": "quota_rate_limit", "retry_at": retry_at})
    if scenario == "paused":
        set_provider_paused(store, "reviewer", providers, paused=True)
    if scenario == "auth failure":
        store.add_audit_event("provider.failure", {"provider": "reviewer", "stage": "REVIEW", "reason": "authentication_failure"})
    if scenario == "invalid live receipt":
        store.add_audit_event("provider.live_acceptance", {
            "provider": "reviewer", "status": "FAIL", "checked_at": now, "review_checked": True,
            "review_ready": False, "failure_reason": "authentication_failure",
        })
    if scenario in {
        "live capacity only", "live capacity later", "durable capacity later", "untrusted live capacity",
        "smoke timeout on another stage", "smoke auth block on another stage",
    }:
        receipt = LiveProviderSmokeResult(
            "FAIL", "reviewer", ExecutionStatus.FAILED, None,
            True, False, True, True, False, False, "quota_rate_limit",
        ).to_payload()
        receipt["checked_at"] = True if scenario == "untrusted live capacity" else now
        store.add_audit_event("provider.live_acceptance", receipt)
    if scenario == "smoke timeout on another stage":
        store.add_audit_event("provider.failure", {
            "provider": "reviewer", "stage": "IMPLEMENT", "task_id": "another-task",
            "reason": "provider_timeout", "retry_at": timeout_retry_at,
        })
    if scenario == "smoke auth block on another stage":
        store.add_audit_event("provider.failure", {"provider": "reviewer", "stage": "IMPLEMENT", "reason": "authentication_failure"})
    if scenario.startswith("strict live"):
        options.strict_live = True
        for adapter in adapters_from_config(config):
            is_builder = adapter.name == "builder"
            stage = "code" if is_builder else "review"
            if stage not in adapter.capabilities:
                continue
            receipt = LiveProviderSmokeResult(
                "PASS", adapter.name, ExecutionStatus.SUCCEEDED, None,
                True, is_builder, not is_builder, True, True, True, None,
                command_fingerprints={stage: provider_command_fingerprint(adapter, stage)},
            ).to_payload()
            receipt["checked_at"] = now - 9500 if is_builder and scenario == "strict live ready peer expires" else now
            store.add_audit_event("provider.live_acceptance", receipt)

    kwargs["provider_check"] = rw.provider_pool_check
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)

    assert report.refused and rig.runs == []
    result = next(check for check in report.to_dict()["preflight"] if check["name"] == "providers")
    assert not result["ok"] and result["fatal"] and result["fix"] == "stagemesh capacity"
    assert result["provider_readiness"] == expected
    if expected == "temporary_capacity":
        retry_at = {
            "reviewer ready": builder_retry_at,
            "live capacity only": live_retry_at,
            "live capacity later": live_retry_at,
            "smoke timeout on another stage": timeout_retry_at,
        }.get(scenario, reviewer_retry_at)
        assert result["provider_retry_at"] == retry_at
    else:
        assert "provider_retry_at" not in result
    assert "cooldown" in result["detail"] or scenario in {"no implementation pool", "live capacity only"}


@pytest.mark.parametrize("role", ["planner", "challenger"])
def test_governed_window_with_no_independent_pair_starts_no_task(tmp_path: Path, role: str) -> None:
    store, project, rig, hooks, options, _config, kwargs = window(tmp_path, ["1"])
    path = project / ".stagemesh" / "config.json"
    providers = {
        name: {
            "command": f'"{sys.executable}" -c "pass" {name}',
            "capabilities": [stage],
        }
        for name, stage in (("coder", "IMPLEMENT"), ("planner", "REVIEW"), ("challenger", "REVIEW"))
    }
    providers[role]["capabilities"] = ["IMPLEMENT"]
    settings = {
        "governance_profile": "governed-sdd",
        "providers": providers,
        "authorization": {"unattended_providers": list(providers)},
        "merging": {"mode": "pr_only"},
        "routing": {"require_independent_review": True},
        "planning_gate": {
            "planner_provider": "planner", "challenger_provider": "challenger",
            "approval_authority": {
                "version": 1, "authority_id": "project-owner:fixture", "approver_id": "github:fixture",
            },
        },
    }
    path.write_text(json.dumps(settings), encoding="utf-8")
    kwargs["provider_check"] = rw.provider_pool_check
    report = rw.run_window(
        store, project, cli_module.load_config(project), options, hooks, base_ref="refs/heads/main", **kwargs,
    )
    assert rig.runs == []
    assert store.conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
    assert "eligible, independent REVIEW providers" in report.not_selected["1"]
    assert "configure distinct authorized REVIEW commands" in report.next_command

    providers[role]["capabilities"] = ["REVIEW"]
    path.write_text(json.dumps(settings), encoding="utf-8")
    assert rw.provider_pool_check(store, cli_module.load_config(project), strict_live=False).ok


@pytest.mark.parametrize("selected, builder_failed", [(None, False), (["1"], False), (["2"], False), (["1"], True)])
def test_one_provider_window_restricts_pickup_to_approved_implementation(tmp_path, monkeypatch, capsys, selected, builder_failed):
    from dataclasses import replace
    from types import SimpleNamespace

    from stagemesh import spec_planning

    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1", "2"], integration_mode="local")
    path = project / ".stagemesh" / "config.json"
    path.write_text(json.dumps({
        "providers": {"builder": {"command": f'"{sys.executable}" -c "pass"', "capabilities": ["IMPLEMENT"]}},
        "authorization": {"unattended_providers": ["builder"]},
        "routing": {"require_independent_review": True},
    }), encoding="utf-8")
    config, providers = cli_module._runtime_provider_selection(cli_module.load_config(project), "builder")
    assert providers == ("builder",)
    assert config.provider_pools["REVIEW"] == ()
    options = replace(options, tasks=selected)
    if builder_failed:
        store.add_audit_event("provider.failure", {
            "provider": "builder", "stage": "IMPLEMENT", "task_id": "1", "reason": "authentication_failure",
        })

    def approval(_store, _project, task_id, boundary, *, baseline_sha, candidate_sha, record_refusal):
        assert boundary == spec_planning.BOUNDARY_PICKUP and not record_refusal
        return SimpleNamespace(allowed=task_id == "1")

    monkeypatch.setattr(spec_planning, "check_accountable_approval", approval)
    kwargs["provider_check"] = rw.provider_pool_check
    try:
        check = rw.provider_pool_check(store, config, strict_live=False, options=options)
        report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)
        if selected == ["2"] or builder_failed:
            assert not check.ok and report.refused and rig.runs == []
            result = cli_module.main([
                "--project", str(project), "run-window", "--tasks", selected[0], "--providers", "builder",
                "--integration", "local", "--no-pr", "--no-advance-baselines", "--plan", "--json",
            ])
            preview = json.loads(capsys.readouterr().out)
            assert result == 2 and not preview["ok"] and preview["would_run"] == [], preview
            assert selected[0] in preview["left_alone"]
        else:
            assert check.ok and check.provider_readiness == "implementation_only"
            assert not report.refused and rig.runs == ["1"]
            picked, skipped = rw.planned_selection(store, options, project, config=config, implementation_only=True)
            assert "2" not in picked
            if selected is None:
                assert "already-approved" in skipped["2"]
    finally:
        store.close()


@pytest.mark.parametrize("problem", ["baseline advanced", "workload changed"])
def test_one_provider_window_rechecks_the_selected_authority(tmp_path, monkeypatch, problem):
    from types import SimpleNamespace

    from stagemesh import spec_planning, workload_preflight

    store, project, _, _, options, config, _ = window(tmp_path, ["1"], integration_mode="local")
    old_baseline, current_baseline = "a" * 40, "b" * 40
    monkeypatch.setattr(rw, "should_advance_baseline_to", lambda *_: problem == "baseline advanced")
    monkeypatch.setattr(GitFacts, "resolve", lambda *_: current_baseline)
    monkeypatch.setattr(store, "task_baseline", lambda _: old_baseline)

    def approval(_store, _project, task_id, _boundary, *, baseline_sha, **_):
        assert problem == "baseline advanced" and task_id == "1"
        return SimpleNamespace(allowed=baseline_sha == old_baseline)

    def check_workload(*_):
        if problem == "workload changed":
            raise workload_preflight.WorkloadPreflightError("workload_selection_changed", "changed workload")

    monkeypatch.setattr(spec_planning, "check_accountable_approval", approval)
    monkeypatch.setattr(workload_preflight, "require_frozen_workload_selection", check_workload)
    try:
        picked, skipped = rw.planned_selection(store, options, project, config=config, implementation_only=True)
        assert picked == [] and "already-approved" in skipped["1"]
    finally:
        store.close()


def test_provider_refresh_can_block_after_initial_planning_advisory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"])
    outcomes = iter([
        rw.Check("planning_roles", False, "new planning unavailable", fatal=False),
        rw.Check("providers", False, "implementation pool became unavailable", fix="stagemesh capacity"),
    ])

    def check(_store, _config, *, strict_live):
        return next(outcomes)

    def adapters(_config, *, unattended):
        assert unattended is True
        return []

    monkeypatch.setattr(rw, "provider_pool_check", check)
    monkeypatch.setattr("stagemesh.providers.adapters_from_config", adapters)
    monkeypatch.setattr("stagemesh.provider_acceptance.refresh_expired_quota_checks", lambda *args, **kwargs: None)
    kwargs["provider_check"] = check

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)

    assert report.refused and rig.runs == []
    assert "implementation pool became unavailable" in report.stop_reason
    assert report.next_command == "stagemesh capacity"


def test_a_local_main_that_is_ahead_or_diverged_refuses_pr_mode(tmp_path: Path) -> None:
    for relation in ("ahead", "diverged"):
        store, project, rig, hooks, options, config, kwargs = window(tmp_path / relation, ["1"])
        hooks.repo_state = lambda relation=relation: RepoState(main_ref="main", main_sha="a" * 40, origin_sha="b" * 40, ahead=2, behind=0, relation=relation)

        report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)

        assert report.refused and f"local main is {relation} origin" in report.stop_reason and rig.runs == []
        assert "feature branch/PR" in report.next_command
        assert "will not push or reset unreviewed work automatically" in report.next_command
        if relation == "ahead":
            assert "git pull cannot remove local-only commits" in report.stop_reason


def test_pr_mode_refuses_when_origin_integration_ref_is_missing(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"])
    hooks.repo_state = lambda: RepoState(main_ref="main", main_sha="a" * 40, origin_sha=None, relation="unknown")

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)

    assert report.refused and rig.runs == []
    assert "one or both refs are missing" in report.stop_reason
    assert "configure origin" in report.next_command


# --- recovery and resume ---------------------------------------------------------------------------------------------------------


def _fake_control(monkeypatch: pytest.MonkeyPatch, states: list[str]):
    rows = [{"id": f"e{i}", "task_id": "1", "process_state": s, "kind": "IMPLEMENTATION", "pid": 1} for i, s in enumerate(states)]
    calls: list[str] = []
    state = {"rows": rows}

    def control(store):
        return {"state": "running", "active_executions": list(state["rows"])}

    class Action:
        execution_id, action = "e0", "RELEASED"

        def to_dict(self):
            return {"execution_id": "e0", "kind": "IMPLEMENTATION", "pid": 1, "process_state": "DEAD", "action": "RELEASED"}

    def recover(store, task_id):
        calls.append(task_id)
        state["rows"] = [r for r in state["rows"] if r["process_state"] != "DEAD"]
        return [Action()]

    monkeypatch.setattr(rw, "queue_control_report", control)
    monkeypatch.setattr(rw, "recover_stale", recover)
    return calls


def test_dead_executions_are_recovered_automatically_before_the_window_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_control(monkeypatch, ["DEAD"])

    report, _s, rig, _ = go(tmp_path, ["1"])

    assert calls == ["1"] and report.ok and rig.runs == ["1"]
    assert report.recovered[0]["action"] == "RELEASED"
    assert "recovered dead executions: e0 (task 1: RELEASED)" in rw.format_window_report(report)


@pytest.mark.parametrize("state", ["LIVE", "UNKNOWN"])
def test_live_or_unknown_executions_fail_closed_with_the_operator_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    calls = _fake_control(monkeypatch, [state])

    report, _s, rig, _ = go(tmp_path, ["1"])

    assert calls == [] and report.refused and rig.runs == []
    if state == "UNKNOWN":
        assert "recover-stale --task 1 --release-unknown --execution e0 --reason" in report.stop_reason
    else:
        assert "is LIVE" in report.stop_reason


def test_a_paused_queue_refuses_to_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rw, "queue_control_report", lambda store: {"state": "paused", "active_executions": []})

    report, _s, _rig, _ = go(tmp_path, ["1"])

    assert report.refused and "queue admission is paused" in report.stop_reason and report.next_command == "stagemesh queue-control resume"


def test_doctor_shows_an_interrupted_window_and_what_to_do(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["1"])
    record_started(store, "abc12345", {"mode": "pr", "duration_seconds": 7200})
    config = cli_module.load_config(project)

    data = readiness.build_readiness(store, project, config, list_prs=None, runtime=FRESH)

    assert data["window"]["state"] == "interrupted" and data["verdict"] == "attention"
    assert any("abc12345 was interrupted" in item for item in data["attention"])
    text = "\n".join(readiness.format_readiness(data))
    assert "last run-window abc12345: INTERRUPTED" in text and "recovers dead executions" in text


def test_an_interrupt_during_the_window_still_writes_the_finished_journal_entry(tmp_path: Path) -> None:
    def interrupt(rig: Rig, task_id: str) -> RunResult:
        raise KeyboardInterrupt

    store, project, _rig, hooks, options, config, kwargs = window(tmp_path, ["1"], {"1": interrupt}, concurrency=1)
    kwargs["list_prs"] = lambda _project: (_ for _ in ()).throw(AssertionError("interrupt cleanup must not call GitHub"))

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)

    assert report.interrupted is True
    assert report.exit_code != 0
    assert report.stop_reason == "interrupted: KeyboardInterrupt"
    entry = last_window(store)
    assert entry["state"] == "finished" and entry["ok"] is False and "interrupted: KeyboardInterrupt" in entry["stop_reason"]


# --- PR-mode safety and the report -----------------------------------------------------------------------------------------------


def test_older_open_wave_prs_are_detected_across_runs_and_listed_in_merge_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, project, _rig, hooks, options, config, kwargs = window(tmp_path, ["1"])
    older = [
        {"number": 301, "headRefName": "wave/task-9", "title": "older", "url": "https://example.invalid/301"},
        {"number": 288, "headRefName": "wave/task-8", "title": "oldest", "url": "https://example.invalid/288"},
    ]
    kwargs["list_prs"] = lambda project: [*older, {"number": 302, "headRefName": "wave/task-1", "title": "task 1", "url": "https://example.invalid/pr/1"}]
    monkeypatch.setattr(readiness, "merge_order", lambda project, prs: sorted(prs, key=lambda pr: pr["number"]))  # no git here: number order

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", **kwargs)

    assert [pr["number"] for pr in report.open_wave_prs] == [288, 301, 302]
    assert [pr["opened_this_window"] for pr in report.open_wave_prs] == [False, False, True]
    text = rw.format_window_report(report)
    assert text.index("1. #288") < text.index("2. #301") < text.index("3. #302") and "(this window)" in text
    assert report.next_command.startswith("review and merge the open wave PRs oldest first")
    assert any(entry for entry in report.readiness["attention"] if "open wave PR" in entry)


def test_wave_prs_are_ordered_by_their_stack_not_by_pr_number(tmp_path: Path) -> None:
    """Branches are stacked in integration order; PR numbers are assigned later, in task order, so they can disagree."""
    from test_survivor_wave import _commit_on, _git, _with_origin

    _store, project = make_store(tmp_path, ["1"])
    _with_origin(tmp_path, project)
    main_ref = _git(project, "symbolic-ref", "HEAD")
    base = _git(project, "rev-parse", main_ref)
    _git(project, "branch", "staging", base)
    first = _commit_on(project, "refs/heads/staging", "w5")  # integrated first
    second = _commit_on(project, "refs/heads/staging", "w4")
    third = _commit_on(project, "refs/heads/staging", "w6")
    for name, sha in (("wave/task-w5", first), ("wave/task-w4", second), ("wave/task-w6", third)):
        _git(project, "push", "-q", "origin", f"{sha}:refs/heads/{name}")
    _git(project, "fetch", "-q", "origin")
    prs = [  # opened in task order, so PR numbers disagree with the stack
        {"number": 297, "headRefName": "wave/task-w4"},
        {"number": 298, "headRefName": "wave/task-w5"},
        {"number": 299, "headRefName": "wave/task-w6"},
    ]

    ordered = readiness.merge_order(project, prs, base=f"origin/{main_ref.removeprefix('refs/heads/')}")

    assert [pr["number"] for pr in ordered] == [298, 297, 299]


def test_blocked_tasks_are_reported_with_the_reason_and_the_window_carries_on(tmp_path: Path) -> None:
    def blocked(rig: Rig, task_id: str) -> RunResult:
        worker = rig.worker_store()
        try:
            worker.block_task(task_id)
        finally:
            worker.close()
        return RunResult("BLOCKED", "task exhausted its remediation budget")

    report, _s, _rig, _ = go(tmp_path, ["1", "2"], {"1": blocked}, concurrency=1)

    outcomes = {t.task_id: t.outcome for t in report.tasks}
    assert outcomes == {"1": "blocked", "2": "done"} and report.ok
    assert "why: task exhausted its remediation budget" in rw.format_window_report(report)


def test_a_window_where_every_task_made_no_progress_is_incomplete_but_runs_all_eligible_work(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report, store, _rig, _ = go(
        tmp_path,
        ["1", "2"],
        {"1": RunResult("NO_PROGRESS", "no change"), "2": RunResult("NO_PROGRESS", "no change")},
        concurrency=1,
        tasks=["1", "2"],
    )

    assert {t.task_id: t.outcome for t in report.tasks} == {"1": "open", "2": "open"}
    assert not report.ok and report.exit_code == rw.EXIT_STOPPED
    assert "no task delivered" in (report.stop_reason or "") and "1, 2" in report.stop_reason
    text = rw.format_window_report(report)
    assert "STOPPED" in text and "OK (" not in text
    assert json.loads(report.options.report_path.read_text(encoding="utf-8"))["ok"] is False
    assert report.next_command.startswith("stagemesh doctor")
    assert "--tasks 1,2" in report.next_command
    assert "--integration pr" in report.next_command and "--pr-only" in report.next_command
    project = Path(store.db_path).parent.parent
    assert cli_module.main(["--project", str(project), "continue", "--task", "1"]) == 2
    refusal = capsys.readouterr().err
    assert "belongs to a PR-mode run-window" in refusal and "--tasks 1,2" in refusal


def test_no_progress_beside_a_delivered_task_or_no_work_stays_ok(tmp_path: Path) -> None:
    report, *_ = go(tmp_path, ["1", "2"], {"1": RunResult("NO_PROGRESS", "no change")}, concurrency=1)
    assert report.ok and report.stop_reason is None and {t.outcome for t in report.tasks} == {"open", "done"}

    empty, *_ = go(tmp_path / "empty", [])
    assert empty.ok and empty.stop_reason is None


def test_step_cap_tasks_are_resumable_and_the_report_says_how_to_resume(tmp_path: Path) -> None:
    report, _s, _rig, _ = go(
        tmp_path,
        ["1"],
        {"1": RunResult("MAX_STEPS", "stopped after 4 steps")},
        tasks=["1"],
        advance_baselines=False,
    )

    assert report.ok and report.tasks[0].resumable and report.next_command.startswith("stagemesh run-window")
    assert "--tasks 1" in report.next_command and "--no-advance-baselines" in report.next_command
    assert "--integration pr" in report.next_command and "--pr-only" in report.next_command


def test_resume_commands_preserve_verification_concurrency_and_ci_mode(tmp_path: Path) -> None:
    report, _store, rig, options = go(
        tmp_path,
        ["1"],
        {"1": RunResult("MAX_STEPS", "stopped after 4 steps")},
        tasks=["1"],
        verification_concurrency=1,
        ci_mode="batch",
    )

    parser = cli_module.build_parser()
    resume = parser.parse_args(shlex.split(report.next_command, comments=True)[1:])
    follow_up = parser.parse_args(follow_up_argv(rw._resume_argv(options), rig.project, "1", duration_seconds=60)[3:])

    assert (resume.verification_concurrency, resume.ci_mode) == (1, "batch")
    assert (follow_up.verification_concurrency, follow_up.ci_mode) == (1, "batch")


def test_local_mode_does_not_prepare_staging_or_open_prs(tmp_path: Path) -> None:
    prepared: list[int] = []
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"], integration_mode="local")

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", prepare_staging=lambda: prepared.append(1), **kwargs)

    assert prepared == []  # local mode has no staging branch; its ahead/diverged repo check is skipped too
    assert rig.prs == [] and report.tasks[0].landing == "locally_integrated"


def test_a_failing_staging_preparation_refuses_to_start(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"])

    def diverged() -> None:
        raise RuntimeError("refs/heads/wave/staging has diverged from refs/heads/main")

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", prepare_staging=diverged, **kwargs)

    assert report.refused and "has diverged" in report.stop_reason and rig.runs == []


def test_window_never_merges_without_explicit_opt_in(tmp_path: Path) -> None:
    store, project, _rig, hooks, options, config, kwargs = window(tmp_path, ["1"])
    def forbidden_merge(record, deadline):
        pytest.fail("default PR window invoked a merge")
    report = rw.run_window(store, project, config, options, hooks,
                           base_ref="refs/heads/main", merge_pr=forbidden_merge, **kwargs)
    assert report.ok and report.merged_prs == []
    assert report.tasks[0].pr_state != "MERGED"
    assert not cli_module.build_parser().parse_args(["run-window"]).auto_merge_ff
    for flag in ("--merge", "--auto-merge"):
        with pytest.raises(SystemExit):
            cli_module.build_parser().parse_args(["run-window", flag])


# --- CLI ---------------------------------------------------------------------------------------------------------------------------


def test_cli_defaults_to_a_safe_45_minute_pr_mode_window() -> None:
    args = cli_module.build_parser().parse_args(["run-window"])

    assert (args.duration, args.concurrency, args.max_steps_per_task, args.integration) == ("45m", None, 8, "pr")
    assert args.plan is False and args.no_pr is False and args.allow_stale_runtime is False and args.strict_live is False
    assert args.report is None and args.tasks is None and args.providers is None


def test_cli_accepts_a_run_scoped_enabled_provider_subset(tmp_path: Path) -> None:
    store, project = make_store(tmp_path, ["1"])
    store.close()
    config, selected = cli_module._runtime_provider_selection(
        cli_module.load_config(project), "AGY,codex,agy"
    )

    assert selected == ("agy", "codex")
    assert config.provider_pools["IMPLEMENT"] == ("codex", "agy")
    assert config.provider_pools["REVIEW"] == ("codex", "agy")
    assert cli_module.build_parser().parse_args(["run-window", "--agents", "agy,codex"]).providers == "agy,codex"
    assert cli_module.build_parser().parse_args(["run-ready", "--providers", "agy,codex"]).providers == "agy,codex"


def test_runtime_provider_subset_rejects_unknown_or_globally_disabled_agents(tmp_path: Path) -> None:
    from dataclasses import replace

    store, project = make_store(tmp_path, ["1"])
    store.close()
    config = cli_module.load_config(project)
    with pytest.raises(cli_module.ConfigValidationError, match="not configured"):
        cli_module._runtime_provider_selection(config, "missing")
    disabled = replace(config, provider_pools={"IMPLEMENT": ("codex",), "REVIEW": ("codex",)})
    with pytest.raises(cli_module.ConfigValidationError, match="globally enabled"):
        cli_module._runtime_provider_selection(disabled, "agy")


def test_cli_concurrency_overrides_only_concurrency() -> None:
    args = cli_module.build_parser().parse_args(["run-window", "--concurrency", "3"])

    assert (args.duration, args.concurrency, args.max_steps_per_task, args.integration) == ("45m", 3, 8, "pr")
    assert args.no_pr is False and args.strict_live is False and args.report is None


def test_cli_help_shows_the_defaults(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli_module.build_parser().parse_args(["run-window", "--help"])
    out = " ".join(capsys.readouterr().out.split())

    assert "default 45m" in out and "default 2)" in out and "default 8)" in out
    assert "pr (default" in out and ".stagemesh/reports/run-window/<timestamp>.json" in out


def test_cli_default_report_path_is_auto_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, project = make_store(tmp_path, ["1"])
    store.close()
    monkeypatch.setattr(rw, "check_runtime", lambda project: FRESH)

    cli_module.main(["--project", str(project), "run-window", "--plan", "--json"])

    # --plan is read-only, but its preflight proves the default report location is creatable
    reports = list((project / ".stagemesh" / "reports" / "run-window").glob("*.json"))
    assert len(reports) == 1


def test_cli_plan_missing_github_source_writes_only_an_explicit_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = tmp_path / ".stagemesh"
    runtime.mkdir()
    config = runtime / "config.json"
    original_config = '{"github":{"owner":"fixture","repo":"fixture"}}'
    config.write_text(original_config, encoding="utf-8")
    args = ["--project", str(tmp_path), "run-window", "--label", "fixture"]

    assert cli_module.main([*args, "--plan"]) == 2
    human = capsys.readouterr().out
    assert "[FAIL] task_sources" in human and "next: stagemesh init" in human
    assert list(runtime.iterdir()) == [config]

    target = tmp_path / "chosen-report.json"
    target.write_text("previous report\n", encoding="utf-8")
    report_args = [*args, "--json", "--report", str(target)]
    assert cli_module.main([*report_args, "--plan", "--verbose"]) == 2
    preview = json.loads(capsys.readouterr().out)
    assert preview["preflight"][0]["name"] == "task_sources" and not preview["ok"]
    assert json.loads(target.read_text(encoding="utf-8")) == preview
    assert list(runtime.iterdir()) == [config]
    assert config.read_text(encoding="utf-8") == original_config

    assert cli_module.main(report_args) == 2
    assert json.loads(capsys.readouterr().out) == preview
    assert json.loads(target.read_text(encoding="utf-8")) == preview


@pytest.mark.parametrize("strict", [False, True])
def test_window_passes_provider_policy_to_child_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strict: bool) -> None:
    store, project = make_store(tmp_path, ["generic-task"])
    store.close()
    seen = {}
    actual_hooks = cli_module._wave_hooks

    def hooks(*args, **kwargs):
        seen.update(kwargs)
        return actual_hooks(*args, **kwargs)

    monkeypatch.setattr(cli_module, "_wave_hooks", hooks)
    monkeypatch.setattr(rw, "check_runtime", lambda project: FRESH)
    argv = ["--project", str(project), "run-window", "--plan", "--json"]
    if strict:
        argv.append("--strict-live")
    assert cli_module.main(argv) in (0, 2)
    assert seen["live_acceptance"] == ("required" if strict else "skip_failed")


def test_cli_plan_is_read_only_and_shows_the_selection(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    store, project = make_store(tmp_path, ["1", "2"])
    store.close()
    monkeypatch.setattr(rw, "check_runtime", lambda project: FRESH)

    code = cli_module.main(["--project", str(project), "run-window", "--plan", "--json", "--report", str(tmp_path / "plan.json")])

    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"preflight", "would_run", "left_alone", "provider_selection", "ok"}
    assert data["would_run"] == ["1", "2"]
    assert code in (0, 2)  # 2 when this machine has no usable provider setup; the selection is shown either way
    again = Store_open(project)
    assert last_window(again) is None  # planning started nothing and journaled nothing
    again.close()


@pytest.mark.parametrize("blocker", [None, "dead", "dirty", "active", "diverged", "unavailable"])
def test_pr_window_refresh_uses_live_tip_or_preserves_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocker: str | None,
) -> None:
    store, project = make_store(tmp_path, ["1"])
    facts = GitFacts(project)
    ref = facts.git.run("symbolic-ref", "HEAD").stdout.strip()
    old = facts.git.head()
    tree = facts.tree(old)
    assert tree
    ancestor = () if blocker == "diverged" else ("-p", old)
    remote = facts.git.run("commit-tree", tree, *ancestor, "-m", "remote update").stdout.strip()
    tracked = f"refs/remotes/origin/{ref.removeprefix('refs/heads/')}"
    facts.git.run("update-ref", tracked, old)
    (project / ".stagemesh" / "runtime-file").write_text("retain", encoding="utf-8")

    # The CI fixture models one independent upstream advance without a network dependency.
    def upstream(_project, _ref, *, plan):
        if blocker == "unavailable":
            return None
        if not plan:
            facts.git.run("update-ref", tracked, remote)
        return remote

    monkeypatch.setattr(rw, "_remote_baseline", upstream)
    if blocker == "dirty":
        (project / "keep.txt").write_text("unsaved work", encoding="utf-8")
    if blocker in {"active", "dead"}:
        kind = ExecutionKind.REVIEW if blocker == "dead" else ExecutionKind.VALIDATION
        store.start_execution(task_id="1", claim_id=None, kind=kind)
    if blocker == "dead":
        monkeypatch.setattr("stagemesh.queue_visibility.classify_process", lambda *_: "DEAD")
        monkeypatch.setattr("stagemesh.operator_actions._process_state", lambda *_: "DEAD")
    preview = rw.check_pr_window_baseline(store, project, ref, plan=True)
    assert not preview.ok
    assert facts.git.head() == facts.resolve(tracked) == old
    if blocker in {"active", "dead"}:
        assert len(list(store.running_executions())) == 1

    startup_recoveries = []
    result = rw.check_pr_window_baseline(store, project, ref, plan=False, startup_recoveries=startup_recoveries)

    assert result.ok == (blocker in {None, "dead"})
    if blocker == "dead":
        assert not list(store.running_executions())
        checks, recovered = rw.preflight(
            store, project, cli_module.load_config(project),
            rw.WindowOptions(report_path=None), base_ref=ref, runtime=FRESH, provider_check=OK_PROVIDERS,
            repo_state=lambda: RepoState(main_ref=ref, main_sha=remote, origin_sha=remote, relation="in_sync"),
            live_baseline=result, startup_recoveries=startup_recoveries,
        )
        assert all(check.ok for check in checks)
        assert [receipt["action"] for receipt in recovered] == ["RELEASED"]
    assert facts.git.head() == (remote if result.ok else old)
    if blocker == "dirty":
        assert (project / "keep.txt").read_text(encoding="utf-8") == "unsaved work"
    assert (project / ".stagemesh" / "runtime-file").read_text(encoding="utf-8") == "retain"
    if result.ok:
        assert result.revision == remote
        assert "fast-forwarded" in result.detail


def test_cli_pr_window_checks_remote_before_source_sync(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, project = make_store(tmp_path, ["1"])
    store.close()
    monkeypatch.setattr(rw, "check_runtime", lambda project: FRESH)
    monkeypatch.setattr(rw, "_remote_baseline", lambda *args, **kwargs: None)

    def unexpected_sync(*args, **kwargs):
        pytest.fail("source synchronization ran on an unverified baseline")

    monkeypatch.setattr(cli_module, "_sync_all_sources", unexpected_sync)
    code = cli_module.main(["--project", str(project), "run-window", "--plan", "--tasks", "1", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code == 2 and data["would_run"] == []
    assert any(c["name"] == "repo" and not c["ok"] and "live origin" in c["detail"] for c in data["preflight"])


def Store_open(project: Path):
    from stagemesh.persistence import Store

    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    return store


def test_cli_rejects_a_bad_duration(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store, project = make_store(tmp_path, ["1"])
    store.close()

    assert cli_module.main(["--project", str(project), "run-window", "--duration", "soon"]) == 2
    assert "duration must look like" in capsys.readouterr().err


def test_pr_mode_refuses_to_start_unless_the_checkout_is_on_the_integration_branch(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"])

    wrong = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", checkout_ref=lambda: "refs/heads/feature", **kwargs)

    assert wrong.refused and rig.runs == []
    assert "project checkout is on refs/heads/feature, not refs/heads/main" in wrong.stop_reason and "unmerged commits" in wrong.stop_reason
    assert wrong.next_command == "git switch main"
    detached = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", checkout_ref=lambda: None, **kwargs)
    assert detached.refused and "a detached HEAD" in detached.stop_reason

    right = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", checkout_ref=lambda: "refs/heads/main", **kwargs)
    assert not right.refused and rig.runs == ["1"]


def test_local_mode_does_not_need_the_checkout_on_the_integration_branch(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"], integration_mode="local")

    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", checkout_ref=lambda: "refs/heads/feature", **kwargs)

    assert not report.refused and rig.runs == ["1"]


def test_survivor_wave_pr_mode_also_refuses_from_the_wrong_branch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store, project = make_store(tmp_path, ["1"])
    store.close()
    (project / ".stagemesh" / "config.json").write_text(json.dumps({"integration_ref": "other"}), encoding="utf-8")

    code = cli_module.main(["--project", str(project), "survivor-wave", "--tasks", "1", "--no-pr"])

    err = capsys.readouterr().err
    assert code == 2 and "project checkout is on" in err and "not refs/heads/other" in err and "git switch other" in err


def test_ff_window_lands_each_task_before_dispatching_the_next(tmp_path: Path) -> None:
    store, project, _rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, required_checks=("web",), concurrency=1)
    store.add_dependency("2", "1")
    merged = []
    original = hooks.run_task
    def run(task, steps):
        if task == "2":
            assert merged == ["1"], "dependent task started before remote landing"
        return original(task, steps)
    hooks.run_task = run
    def land(record, deadline):
        merged.append(record.task_id)
        return {"merged": True, "pr": len(merged), "candidate_sha": record.integrated_candidate}
    report = rw.run_window(store, project, config, options, hooks,
                           base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert report.ok and merged == ["1", "2"]
    assert all(t.pr_state == "MERGED" and not t.ready_for_merge for t in report.tasks)
    assert len(report.to_dict()["merged_prs"]) == 2


def test_ff_window_stops_before_dependents_when_merge_is_refused(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, required_checks=("web",), concurrency=1)
    store.add_dependency("2", "1")
    report = rw.run_window(store, project, config, options, hooks,
        base_ref="refs/heads/main", merge_pr=lambda record, deadline: {"merged": False, "reason": "CI failed"}, **kwargs)
    assert not report.ok and report.exit_code == 1 and rig.runs == ["1"]
    assert "CI failed" in report.stop_reason and report.tasks[0].pr_state != "MERGED"


@pytest.mark.parametrize("overrides", [{"concurrency": 0}, {"required_checks": ()}, {"open_prs": False}, {"integration_mode": "local"}])
def test_ff_window_refuses_incompatible_options(tmp_path: Path, overrides) -> None:
    opts = {"auto_merge_ff": True, "concurrency": 1, "required_checks": ("web",)}
    opts.update(overrides)
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["1"], **opts)
    report = rw.run_window(store, project, config, options, hooks,
        base_ref="refs/heads/main", merge_pr=lambda r,d: {"merged": True}, **kwargs)
    assert report.refused and rig.runs == []


def test_ff_window_refuses_prior_unmerged_prs(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1"], auto_merge_ff=True, concurrency=1, required_checks=("web",))
    kwargs["list_prs"] = lambda project: [{"number": 3}]
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main",
        merge_pr=lambda r,d: {"merged": True}, **kwargs)
    assert report.refused and rig.runs == [] and "prior_prs" in report.stop_reason


@pytest.mark.parametrize("workers", [2, 5])
def test_parallel_ff_finishes_workers_then_lands_in_ancestry_not_task_order(tmp_path: Path, workers: int) -> None:
    import threading

    ids = [str(number) for number in range(1, workers + 1)]
    barrier = threading.Barrier(workers)
    finished = []
    def work(rig, task_id):
        barrier.wait(timeout=10)
        result = rig.finish_done(task_id)
        with rig.lock:
            finished.append(task_id)
        return result
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ids, {task_id: work for task_id in ids},
        auto_merge_ff=True, required_checks=("web",), concurrency=workers)
    # Integration order is the reverse of task/PR listing order.
    default_ancestry = hooks.is_ancestor
    hooks.is_ancestor = lambda older, newer: (
        int(older[0]) > int(newer[0])
        if older[0].isdigit() and newer[0].isdigit()
        else default_ancestry(older, newer)
    )
    landed = []
    def land(record, deadline):
        assert sorted(finished) == ids
        assert not list(store.running_executions())
        landed.append(record.task_id)
        return {"merged": True, "candidate_sha": record.integrated_candidate}
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert report.ok and sorted(rig.runs) == ids
    assert landed == list(reversed(ids))
    assert all(record.landing == "fast_forward_merged" for record in report.tasks)


def test_parallel_ff_preserves_all_prs_when_first_landing_fails(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=2, required_checks=("web",))
    hooks.is_ancestor = lambda older, newer: older.startswith("1") and newer.startswith("2")
    attempted = []
    def land(record, deadline):
        attempted.append(record.task_id)
        return {"merged": False, "reason": "hosted checks failed"}
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert not report.ok and attempted == ["1"] and sorted(rig.runs) == ["1", "2"]
    assert all(record.pr_url and record.ready_for_merge for record in report.tasks)
    assert not report.merged_prs


def test_parallel_ff_refuses_unrelated_candidates_before_landing_any(tmp_path: Path) -> None:
    store, project, _rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=2, required_checks=("web",))
    hooks.is_ancestor = lambda older, newer: False
    attempted = []
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main",
        merge_pr=lambda record, deadline: attempted.append(record.task_id), **kwargs)
    assert not report.ok and not attempted and "ancestry chain" in report.stop_reason
    assert not any(record.pr_url for record in report.tasks)
    assert all(record.resumable for record in report.tasks)


def test_parallel_ff_resumes_entire_owned_stack_before_new_work(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2", "3"], auto_merge_ff=True, concurrency=2, required_checks=("web",))
    hooks.run_task("1", 8)
    hooks.run_task("2", 8)
    rig.runs.clear()
    hooks.is_ancestor = lambda older, newer: older.startswith("1") and newer.startswith("2")
    kwargs["list_prs"] = lambda project: [
        {"headRefName": "wave/task-2", "url": "https://github.com/x/y/pull/2"},
        {"headRefName": "wave/task-1", "url": "https://github.com/x/y/pull/1"},
    ]
    landed = []
    original = hooks.run_task
    def work(task_id, steps):
        assert landed == ["1", "2"]
        return original(task_id, steps)
    hooks.run_task = work
    def land(record, deadline):
        landed.append(record.task_id)
        return {"merged": True, "candidate_sha": record.integrated_candidate}
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert report.ok and landed == ["1", "2", "3"] and rig.runs == ["3"]
    assert all(record["resumed"] for record in report.merged_prs[:2])


def test_parallel_ff_refuses_pending_stack_with_unowned_member(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1"], auto_merge_ff=True, concurrency=2, required_checks=("web",))
    hooks.run_task("1", 8)
    rig.runs.clear()
    kwargs["list_prs"] = lambda project: [
        {"headRefName": "wave/task-1", "url": "https://github.com/x/y/pull/1"},
        {"headRefName": "wave/task-foreign", "url": "https://github.com/x/y/pull/2"},
    ]
    landed = []
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main",
        merge_pr=lambda record, deadline: landed.append(record.task_id), **kwargs)
    assert report.refused and not rig.runs and not landed


def test_parallel_ff_pending_stack_obeys_task_budget(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2", "3"], auto_merge_ff=True, concurrency=3,
        required_checks=("web",), max_tasks=1)
    for task_id in ("1", "2", "3"):
        hooks.run_task(task_id, 8)
    rig.runs.clear()
    hooks.is_ancestor = lambda older, newer: int(older[0]) < int(newer[0])
    kwargs["list_prs"] = lambda project: [
        {"headRefName": f"wave/task-{task_id}", "url": f"https://github.com/x/y/pull/{task_id}"}
        for task_id in ("3", "1", "2")
    ]
    landed = []
    def land(record, deadline):
        landed.append(record.task_id)
        return {"merged": True, "candidate_sha": record.integrated_candidate}
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert report.ok and report.task_limit_reached and landed == ["1"] and not rig.runs


def test_parallel_ff_pause_between_landings_retains_remaining_prs(tmp_path: Path) -> None:
    from stagemesh.parallel import request_queue_control

    store, project, _rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=2, required_checks=("web",))
    hooks.is_ancestor = lambda older, newer: older.startswith("1") and newer.startswith("2")
    landed = []
    def land(record, deadline):
        landed.append(record.task_id)
        request_queue_control(store, "paused", reason="pause between stack members")
        return {"merged": True, "candidate_sha": record.integrated_candidate}
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert not report.ok and landed == ["1"] and report.stop_reason == "queue admission paused"
    remaining = next(record for record in report.tasks if record.task_id == "2")
    assert remaining.pr_url and remaining.ready_for_merge


def test_parallel_ff_restart_refuses_descendant_with_deferred_ancestor(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=2, required_checks=("web",))
    hooks.run_task("1", 8)
    hooks.run_task("2", 8)
    store.advance_task("1", Stage.INTEGRATE)  # ancestor publication was interrupted
    rig.runs.clear()
    hooks.main_sha = lambda: "a" * 40
    hooks.is_ancestor = lambda older, newer: older == newer or (older.startswith("1") and newer.startswith("2"))
    kwargs["list_prs"] = lambda project: [
        {"headRefName": "wave/task-2", "url": "https://github.com/x/y/pull/2"},
    ]
    landed = []
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main",
        merge_pr=lambda record, deadline: landed.append(record.task_id), **kwargs)
    assert report.refused and not landed and not rig.runs
    assert "unlanded task 1" in report.stop_reason


def test_parallel_ff_publication_failure_never_publishes_descendants(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=2, required_checks=("web",))
    hooks.is_ancestor = lambda older, newer: older.startswith("2") and newer.startswith("1")
    published, landed = [], []
    def publish(record):
        published.append(record.task_id)
        raise OSError("ancestor publication unavailable")
    hooks.open_pr = publish
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main",
        merge_pr=lambda record, deadline: landed.append(record.task_id), **kwargs)
    assert not report.ok and published == ["2"] and not landed
    assert all(record.resumable and not record.pr_url for record in report.tasks)


def test_parallel_ff_validates_entire_pending_set_before_first_merge(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=2, required_checks=("web",))
    for task_id in ("1", "2"):
        hooks.run_task(task_id, 8)
    rig.runs.clear()
    hooks.is_ancestor = lambda older, newer: older.startswith("1") and newer.startswith("2")
    kwargs["list_prs"] = lambda project: [
        {"headRefName": f"wave/task-{task_id}", "url": f"https://github.com/x/y/pull/{task_id}"}
        for task_id in ("1", "2")
    ]
    validated, landed = [], []
    def land(record, deadline):
        landed.append(record.task_id)
        return {"merged": True}
    def validate(records, deadline):
        validated.append([record.task_id for record in records])
        return "later PR head changed"
    land.validate_records = validate
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert report.refused and validated == [["1", "2"]] and not landed and not rig.runs


@pytest.mark.parametrize("republished", [False, True])
def test_ff_window_resumes_one_owned_evidenced_pr_before_new_work(tmp_path: Path, republished) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=1, required_checks=("web",))
    hooks.run_task("1", 8)
    assert store.get_task("1")["stage"] == "DONE"
    head_ref = "wave/task-1" + ("-" + store.latest_candidate("1")["sha"][:7] if republished else "")
    kwargs["list_prs"] = lambda project: [{"number": 7, "headRefName": head_ref, "url": "https://github.com/x/y/pull/7"}]
    landed = []
    def land(record, deadline):
        landed.append(record.task_id)
        return {"merged": True, "pr": len(landed), "candidate_sha": record.integrated_candidate}
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert report.ok and landed == ["1", "2"]
    assert report.merged_prs[0]["resumed"] is True
    assert rig.runs.count("1") == 1


def test_ff_window_honors_pause_after_landing_before_next_dispatch(tmp_path: Path) -> None:
    from stagemesh.parallel import request_queue_control
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=1, required_checks=("web",))
    store.add_dependency("2", "1")  # next delivery frontier, not independent work already admitted
    def land(record, deadline):
        request_queue_control(store, "paused", reason="pause after first landing")
        return {"merged": True, "pr": 1, "candidate_sha": record.integrated_candidate}
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert not report.ok and rig.runs == ["1"] and len(report.merged_prs) == 1
    assert report.stop_reason == "queue admission paused"


def test_ff_lookup_failure_is_a_reported_preflight_refusal(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1"], auto_merge_ff=True, concurrency=1, required_checks=("web",))
    kwargs["list_prs"] = lambda project: (_ for _ in ()).throw(OSError("GitHub unavailable"))
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main",
        merge_pr=lambda record, deadline: {"merged": True}, **kwargs)
    assert report.refused and rig.runs == [] and "GitHub unavailable" in report.stop_reason
    assert options.report_path.exists()


def test_ff_partial_landing_is_not_reported_as_a_completed_merge(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=1, required_checks=("web",))
    store.add_dependency("2", "1")  # remote/local landing must complete before dependent dispatch
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main",
        merge_pr=lambda record, deadline: {"merged": False, "remote_landed": True, "local_synced": False,
            "pr": 7, "reason": "local sync blocked"}, **kwargs)
    assert not report.ok and rig.runs == ["1"]
    assert report.merged_prs == [] and report.landing_results[0]["remote_landed"] is True
    assert report.tasks[0].landing == "remote_landed_sync_blocked"
    assert "local sync blocked" in rw.format_window_report(report)


def test_ff_recovers_journaled_landing_missing_from_open_pr_listing(tmp_path: Path) -> None:
    from stagemesh.survivor_wave import TaskRecord
    store, project, _rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=1, required_checks=("web",))
    hooks.run_task("1", 8)
    sha = store.latest_candidate("1")["sha"]
    recovered = TaskRecord("1", outcome="done", ready_for_merge=True,
        pr_url="https://github.com/x/y/pull/7", integrated_candidate=sha)
    calls = []
    def land(record, deadline):
        calls.append(record.task_id)
        return {"merged": True, "pr": 7, "candidate_sha": record.integrated_candidate}
    land.pending_records = lambda: [recovered]
    kwargs["list_prs"] = lambda project: []
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert report.ok and calls == ["1", "2"] and report.merged_prs[0]["resumed"]



def test_unpublished_work_resumes_after_main_guard_without_reimplementation(tmp_path: Path) -> None:
    store, project, rig, hooks, options, config, kwargs = window(tmp_path, ["241"], max_tasks=1, concurrency=1)
    tip = {"sha": "a" * 40}
    hooks.main_sha = lambda: tip["sha"]
    hooks.repo_state = lambda: RepoState(main_ref="main", main_sha=tip["sha"], origin_sha=tip["sha"], relation="in_sync")

    def finish_while_main_advances(rig, task_id):
        result = rig.finish_done(task_id)
        tip["sha"] = "b" * 40
        return result

    rig.behaviour["241"] = finish_while_main_advances
    first = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", staging_ref="refs/heads/wave/staging", **kwargs)
    assert not first.ok and first.to_dict()["main_moved"]
    assert "local main moved in PR mode" in first.stop_reason
    assert rig.prs == []
    task = store.get_task("241")
    assert (task["stage"], task["status"]) == ("INTEGRATE", "OPEN")
    assert first.tasks[0].resumable and first.tasks[0].landing == "staged_not_published"
    candidates = [tuple(row) for row in store.conn.execute("SELECT * FROM candidates WHERE task_id='241'")]
    evidence = [tuple(row) for row in store.conn.execute("SELECT * FROM evidence WHERE task_id='241'")]
    advances_before = list(rig.advanced)

    def finish_integration_only(rig, task_id):
        worker = rig.worker_store()
        try:
            assert worker.get_task(task_id)["stage"] == "INTEGRATE"
            worker.advance_task(task_id, Stage.DONE)
        finally:
            worker.close()
        return RunResult("DONE")

    rig.behaviour["241"] = finish_integration_only
    second = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", staging_ref="refs/heads/wave/staging", **kwargs)
    assert second.ok and second.tasks[0].landing == "pr_opened"
    assert rig.prs == ["241"] and rig.advanced == advances_before
    assert candidates == [tuple(row) for row in store.conn.execute("SELECT * FROM candidates WHERE task_id='241'")]
    assert evidence == [tuple(row) for row in store.conn.execute("SELECT * FROM evidence WHERE task_id='241'")]
    third = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", staging_ref="refs/heads/wave/staging", **kwargs)
    assert third.ok and third.selected == [] and rig.prs == ["241"]


def test_failed_pr_publication_preserves_a_resumable_integration_stage(tmp_path: Path) -> None:
    store, project, _rig, hooks, options, config, kwargs = window(tmp_path, ["241"], max_tasks=1, concurrency=1)
    hooks.open_pr = lambda record: (_ for _ in ()).throw(RuntimeError("publication unavailable"))
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", staging_ref="refs/heads/wave/staging", **kwargs)
    assert not report.ok
    assert report.tasks[0].landing == "pr_failed" and report.tasks[0].resumable
    assert report.tasks[0].integrated_candidate == store.latest_candidate("241")["sha"]
    assert (store.get_task("241")["stage"], store.get_task("241")["status"]) == ("INTEGRATE", "OPEN")
    assert report.tasks[0].validation == report.tasks[0].review == report.tasks[0].integration == "PASSED"
    assert not store.has_active_claim("241") and not list(store.running_executions())


def test_landing_refresh_recovers_entire_remaining_suffix_without_relanding_old_heads(tmp_path):
    store, project, _rig, hooks, options, config, kwargs = window(
        tmp_path, ["1", "2"], auto_merge_ff=True, concurrency=2, required_checks=("web",))
    hooks.is_ancestor = lambda old, new: old.startswith("1") and new.startswith("2")
    attempts, recovered = [], []
    def land(record, deadline):
        attempts.append(record.task_id)
        return {"merged": False, "remote_landed": False, "refresh_required": True, "reason": "conflict"}
    def recover(records, failure, deadline, passed_hooks, passed_options):
        recovered.extend(record.task_id for record in records)
        return {"ok": True, "waves": [], "merged_prs": [{"merged": True, "pr": n} for n in (3, 4)], "landing_results": []}
    land.recover = recover
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert report.ok and attempts == ["1"] and recovered == ["1", "2"]
    assert len(report.merged_prs) == 2


@pytest.mark.parametrize("remote_landed", [None, True])
def test_partial_or_unknown_landing_never_enters_refresh_callback(tmp_path, remote_landed):
    store, project, _rig, hooks, options, config, kwargs = window(
        tmp_path, ["1"], auto_merge_ff=True, concurrency=1, required_checks=("web",))
    def land(record, deadline):
        return {"merged": False, "remote_landed": remote_landed, "refresh_required": True, "reason": "reconcile"}
    land.recover = lambda *args: pytest.fail("uncertain landing was refreshed")
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land, **kwargs)
    assert not report.ok and "reconcile" in report.stop_reason


def test_active_recovery_resumes_before_new_work_without_resetting_old_staging(tmp_path):
    store, project, rig, hooks, options, config, kwargs = window(
        tmp_path, ["1"], auto_merge_ff=True, concurrency=1, required_checks=("web",))
    def land(record, deadline):
        pytest.fail("original pending PR was relanded during recovery resume")
    land.active_recovery = lambda: {"records": [{"task_id": "1"}]}
    land.recovery_preflight = lambda pending: None
    def resume(deadline, passed_hooks, passed_options):
        store.advance_task("1", Stage.DONE)
        return {"ok": True, "waves": [], "merged_prs": [{"merged": True}], "landing_results": []}
    land.resume_recovery = resume
    kwargs["list_prs"] = lambda project: [{"url": "https://example.invalid/pull/1", "headRefName": "wave/task-1"}]
    report = rw.run_window(store, project, config, options, hooks, base_ref="refs/heads/main", merge_pr=land,
                           prepare_staging=lambda: pytest.fail("generic staging reset during recovery"), **kwargs)
    assert report.ok and not rig.runs and len(report.merged_prs) == 1
