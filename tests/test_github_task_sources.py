import json
from dataclasses import replace
from http.client import IncompleteRead

import pytest
from autonomy_support import commit, git, init_repo

from stagemesh.cli import _sync_all_sources
from stagemesh.config import load_config
from stagemesh.domain import EvidenceKind, EvidenceStatus, Stage, TaskStatus
from stagemesh.github import GitHubClient
from stagemesh.operator_actions import task_details
from stagemesh.persistence import Store
from stagemesh.scheduling import Scheduler
from stagemesh.task_sources import (
    BLOCKED_OUTBOUND_LABEL,
    ConfiguredGitHubTaskSource,
    DiscoveredTask,
    GitHubApiIssueSource,
    GitHubIssueSource,
    GitHubOutboundSync,
    reconcile_completed_spec_dependencies,
    reconcile_project_spec_dependencies,
    sync_source,
    task_sources_from_config,
)

_SPEC_PIN = "5d440c450f52253a81cef81c04dd272790bb7299"


def _completed_spec_pair(
    *, state="CLOSED", status="DONE", pin=_SPEC_PIN, include_other=True, declare_spec=True
):
    dependencies = (("137",) if declare_spec else ()) + (("20",) if include_other else ())
    implementation = DiscoveredTask(
        "github",
        "138",
        "implementation",
        labels=("stagemesh:ready",),
        dependencies=dependencies,
        body=(
            "Governing specification issue: #137\n"
            f"Approved specification commit: `{pin}`\n"
        ),
    )
    specification = DiscoveredTask(
        "github",
        "137",
        "specification",
        eligible=False,
        state=state,
        body=(
            "Specification for implementation: #138\n"
            f"StageMesh status: {status} - accepted\n"
            f"The merged specification is on main at {pin}.\n"
        ),
    )
    return [implementation, specification]


def test_configured_github_task_source_is_loaded_from_config(tmp_path):
    config_dir = tmp_path / ".stagemesh"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "github": {"owner": "example", "repo": "repo"},
                "task_sources": [
                    {
                        "name": "github-ready",
                        "type": "github",
                        "labels": ["status:QUEUED"],
                        "excluded_labels": ["stagemesh:blocked"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    config = load_config(tmp_path)
    sources = task_sources_from_config(config)

    assert len(sources) == 1
    assert isinstance(sources[0], ConfiguredGitHubTaskSource)
    assert sources[0].name == "github-ready"
    assert sources[0].labels == ("status:QUEUED",)
    assert sources[0].excluded_labels == ("stagemesh:blocked",)


def test_github_task_source_filters_to_required_labels():
    source = ConfiguredGitHubTaskSource(
        "example",
        "repo",
        None,
        labels=("status:QUEUED",),
        excluded_labels=("stagemesh:blocked", "status:REMEDIATING"),
    )
    source.source = _FakeIssueSource(
        [
            DiscoveredTask("github", "1", "ready", labels=("status:QUEUED",)),
            DiscoveredTask("github", "2", "other", labels=("bug",)),
            DiscoveredTask("github", "3", "blocked", labels=("status:QUEUED", "stagemesh:blocked")),
            DiscoveredTask("github", "4", "remediating", labels=("status:QUEUED", "status:REMEDIATING")),
        ]
    )

    tasks = source.discover()

    assert [(task.source_id, task.eligible) for task in tasks] == [
        ("1", True),
        ("2", False),
        ("3", False),
        ("4", False),
    ]


def test_github_issue_source_blocks_deferred_and_blocked_labels():
    tasks, status = GitHubIssueSource(
        [
            {"number": 1, "title": "ready", "labels": [{"name": "stagemesh:ready"}]},
            {"number": 2, "title": "blocked", "labels": [{"name": "stagemesh:blocked"}]},
            {"number": 3, "title": "deferred", "labels": [{"name": "stagemesh:deferred"}]},
            {"number": 4, "title": "status blocked", "labels": [{"name": "status:BLOCKED"}]},
            {"number": 5, "title": "remediating", "labels": [{"name": "status:REMEDIATING"}]},
        ]
    ).discover()

    assert status == "OK"
    assert [(task.source_id, task.eligible, task.labels) for task in tasks] == [
        ("1", True, ("stagemesh:ready",)),
        ("2", False, ("stagemesh:blocked",)),
        ("3", False, ("stagemesh:deferred",)),
        ("4", False, ("status:BLOCKED",)),
        ("5", False, ("status:REMEDIATING",)),
    ]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("<!-- stagemesh-program:v2 -->\nThis parent is tracking-only.", "source program/tracking container"),
        (
            "<!-- stagemesh-operations-gate:v1 -->\nStageMesh status: BLOCKED",
            "source operations gate requires a non-code adapter",
        ),
        ("Allowed files: No repository file edits.", "source task permits no repository file edits"),
        (
            "## Allowed files\n\n- No repository file edits. Review evidence is recorded as GitHub metadata.",
            "source task permits no repository file edits",
        ),
    ],
)
def test_github_issue_contract_overrides_a_stale_ready_label(body, reason):
    tasks, status = GitHubIssueSource(
        [{"number": 2, "title": "not executable", "body": body, "labels": [{"name": "stagemesh:ready"}]}]
    ).discover()

    assert status == "OK"
    assert tasks[0].eligible is False
    assert tasks[0].eligibility_reason == reason


def test_github_dependency_parser_does_not_treat_pull_requests_as_issue_dependencies():
    tasks, _status = GitHubIssueSource(
        [
            {
                "number": 122,
                "title": "mixed dependencies",
                "body": "Depends on: PR #1, #3, #46\nRequires: pull request #70 and #71",
                "labels": [{"name": "stagemesh:ready"}],
            }
        ]
    ).discover()

    assert tasks[0].dependencies == ("3", "46", "71")


def test_completed_approved_merged_pinned_spec_satisfies_only_its_bound_dependency():
    tasks = reconcile_completed_spec_dependencies(
        _completed_spec_pair(declare_spec=False), commit_is_merged=lambda commit: commit == _SPEC_PIN
    )

    assert tasks[0].dependencies == ("20",)
    assert tasks[0].satisfied_dependencies == (("137", _SPEC_PIN),)


@pytest.mark.parametrize("explicit_pin", [_SPEC_PIN, "a" * 40])
def test_closed_spec_accepts_the_explicit_pin_and_rejects_a_conflicting_pin(explicit_pin):
    implementation, specification = _completed_spec_pair()
    body = (
        "Specification for implementation: #138\nStageMesh status: DONE — specification published.\n"
        f"Approved specification commit: `{explicit_pin}` "
        "([merged PR #263](https://github.com/example/repo/pull/263))\n"
    )
    if explicit_pin != _SPEC_PIN:
        body += f"The previous spec merged at {_SPEC_PIN}.\n"
    pair = [implementation, replace(specification, body=body)]
    tasks = reconcile_completed_spec_dependencies(pair, commit_is_merged=lambda commit: commit == _SPEC_PIN)

    assert tasks[0].satisfied_dependencies == ((("137", _SPEC_PIN),) if explicit_pin == _SPEC_PIN else ())
    assert ("137" in tasks[0].dependencies) == (explicit_pin != _SPEC_PIN)


@pytest.mark.parametrize("declaration", ["comment", "fence", "foreign-pr", "unapproved"])
def test_completed_spec_requires_a_visible_matching_merged_pin(declaration):
    implementation, specification = _completed_spec_pair()
    stub = f"Approved specification commit: `{_SPEC_PIN}`"
    pin = stub + " ([merged PR #263](https://github.com/example/repo/pull/263))"
    implementation = replace(implementation, body=f"Governing specification issue: #137\n{pin}")
    claims = {
        "comment": f"<!--\n{pin}\n-->",
        "fence": f"~~~md\n{pin}\n~~~",
        "foreign-pr": pin.replace("example/repo", "foreign/repo"),
        "unapproved": stub + " (awaiting approval)",
    }
    body = f"Specification for implementation: #138\nStageMesh status: DONE\n{claims[declaration]}"
    tasks = reconcile_completed_spec_dependencies(
        [implementation, replace(specification, body=body)], commit_is_merged=lambda _: True,
    )
    assert tasks[0].satisfied_dependencies == ()
    assert "137" in tasks[0].dependencies


@pytest.mark.parametrize("declaration", ["comment", "fence", "mismatched-pr"])
def test_completed_spec_requires_a_visible_valid_implementation_pin(declaration):
    from stagemesh.approved_project_spec import ApprovedProjectSpecError, _pin

    implementation, specification = _completed_spec_pair()
    pin = f"Approved specification commit: `{_SPEC_PIN}`"
    invalid = {
        "comment": f"<!--\n{pin}\n-->",
        "fence": f"~~~md\n{pin}\n~~~",
        "mismatched-pr": pin + " ([merged PR #263](https://github.com/example/repo/pull/999))",
    }
    body = f"Governing specification issue: #137\n{invalid[declaration]}"
    tasks = reconcile_completed_spec_dependencies(
        [replace(implementation, body=body), specification], commit_is_merged=lambda _: True,
    )
    assert tasks[0].satisfied_dependencies == ()
    assert "137" in tasks[0].dependencies
    with pytest.raises(ApprovedProjectSpecError, match="exact merged PR pin"):
        _pin(body)


def test_project_reconciliation_proves_the_pin_is_on_the_integration_branch(tmp_path):
    project = init_repo(tmp_path / "project")
    pin = commit(project, {"spec.md": "approved\n"}, "merge approved spec")

    tasks = reconcile_project_spec_dependencies(
        _completed_spec_pair(pin=pin, declare_spec=False), project, "refs/heads/main"
    )

    assert tasks[0].dependencies == ("20",)
    assert tasks[0].satisfied_dependencies == (("137", pin),)


def test_project_reconciliation_rejects_a_pin_that_exists_only_off_integration(tmp_path):
    project = init_repo(tmp_path / "project")
    commit(project, {"base.md": "base\n"}, "base")
    git(project, "switch", "-q", "-c", "unmerged-spec")
    pin = commit(project, {"spec.md": "not merged\n"}, "unmerged spec")
    git(project, "switch", "-q", "main")

    tasks = reconcile_project_spec_dependencies(
        _completed_spec_pair(pin=pin, declare_spec=False), project, "refs/heads/main"
    )

    assert tasks[0].dependencies == ("20", "137")
    assert tasks[0].satisfied_dependencies == ()


@pytest.mark.parametrize(
    ("pair", "merged"),
    [
        (_completed_spec_pair(state="OPEN"), True),
        (_completed_spec_pair(status="APPROVED"), True),
        (_completed_spec_pair(pin="a" * 40), False),
    ],
)
def test_closed_issue_without_complete_merged_pin_proof_remains_a_dependency(pair, merged):
    tasks = reconcile_completed_spec_dependencies(pair, commit_is_merged=lambda _commit: merged)

    assert tasks[0].dependencies == ("137", "20")
    assert tasks[0].satisfied_dependencies == ()


def test_verified_spec_completion_clears_stale_edge_during_preserving_refresh(tmp_path):
    store = _store(tmp_path)
    try:
        sync_source(
            store,
            [
                DiscoveredTask(
                    "github", "137", "unfinished spec", eligible=False, labels=("stagemesh:blocked",)
                ),
                DiscoveredTask(
                    "github",
                    "138",
                    "implementation",
                    labels=("stagemesh:ready",),
                    dependencies=("137",),
                ),
            ],
        )
        assert store.incomplete_dependencies("138") == ["137"]

        discovered = reconcile_completed_spec_dependencies(
            _completed_spec_pair(include_other=False, declare_spec=False),
            commit_is_merged=lambda _commit: True,
        )
        sync_source(store, discovered, preserve_existing_dependencies=True)

        assert store.incomplete_dependencies("138") == []
        assert Scheduler(store).decision("138").eligible
        assert store.source_state("github", "138")["satisfied_dependencies"] == [
            {"task_id": "137", "kind": "approved_merged_spec", "commit": _SPEC_PIN}
        ]
        event = store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type='task.dependency_satisfied' ORDER BY created_at DESC"
        ).fetchone()
        assert event is not None
        assert json.loads(event["payload"])["dependency_task_id"] == "137"
    finally:
        store.close()


def test_normal_source_refresh_reconciles_completed_spec_dependency(tmp_path, monkeypatch):
    project = init_repo(tmp_path / "project")
    pin = commit(project, {"spec.md": "approved\n"}, "merge approved spec")
    store = _store(tmp_path)

    class Source:
        def discover(self):
            return _completed_spec_pair(pin=pin, include_other=False, declare_spec=False)

    try:
        sync_source(
            store,
            [
                DiscoveredTask(
                    "github", "137", "unfinished spec", eligible=False, labels=("stagemesh:blocked",)
                ),
                DiscoveredTask(
                    "github",
                    "138",
                    "implementation",
                    labels=("stagemesh:ready",),
                    dependencies=("137",),
                ),
            ],
        )
        monkeypatch.setattr("stagemesh.cli.task_sources_from_config", lambda _config: [Source()])

        _sync_all_sources(
            store,
            project,
            None,
            None,
            preserve_existing_dependencies=True,
            integration_ref="refs/heads/main",
        )

        assert store.incomplete_dependencies("138") == []
        assert Scheduler(store).decision("138").eligible
    finally:
        store.close()


def test_normal_refresh_restores_governing_spec_hold_until_pin_is_on_integration(
    tmp_path, monkeypatch
):
    project = init_repo(tmp_path / "project")
    commit(project, {"base.md": "base\n"}, "base")
    git(project, "switch", "-q", "-c", "unmerged-spec")
    pin = commit(project, {"spec.md": "not merged\n"}, "unmerged spec")
    git(project, "switch", "-q", "main")
    store = _store(tmp_path)

    class Source:
        def discover(self):
            return _completed_spec_pair(pin=pin, include_other=False, declare_spec=False)

    try:
        sync_source(
            store,
            [
                DiscoveredTask(
                    "github", "137", "unfinished spec", eligible=False, labels=("stagemesh:blocked",)
                ),
                DiscoveredTask("github", "138", "implementation", labels=("stagemesh:ready",)),
            ],
        )
        assert store.incomplete_dependencies("138") == []
        monkeypatch.setattr("stagemesh.cli.task_sources_from_config", lambda _config: [Source()])

        _sync_all_sources(
            store,
            project,
            None,
            None,
            preserve_existing_dependencies=True,
            integration_ref="refs/heads/main",
        )

        assert store.incomplete_dependencies("138") == ["137"]
        assert Scheduler(store).decision("138").reason == "waiting for 137"
    finally:
        store.close()


class _FakeIssueSource:
    def __init__(self, tasks):
        self.tasks = tasks

    def discover(self):
        return self.tasks, "OK", None


def test_unavailable_github_source_warns_instead_of_looking_empty(capsys):
    source = ConfiguredGitHubTaskSource("example", "repo", None, labels=("stagemesh:ready",))
    source.source.discover = lambda: ([], "STALE", None)

    assert source.discover() == []
    assert "unavailable (STALE)" in capsys.readouterr().err


@pytest.mark.parametrize("interruptions", [0, 1, 3])
def test_github_api_issue_source_paginates_all_issue_states(monkeypatch, interruptions):
    calls = []
    page_one = [
        {"number": i, "title": f"closed {i}", "state": "closed", "labels": []}
        for i in range(1, 101)
    ]
    page_two = [
        {
            "number": 148,
            "title": "desired ready",
            "state": "open",
            "labels": [{"name": "stagemesh:ready"}],
        }
    ]

    def fake_urlopen(request, timeout):
        assert timeout == 20
        page = 1 if request.full_url.endswith("page=1") else 2
        calls.append(page)
        if page == 1:
            return _JsonResponse(page_one)
        return _JsonResponse(page_two, interrupted=calls.count(2) <= interruptions)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("stagemesh.task_sources.time.sleep", lambda _seconds: None)

    source = GitHubApiIssueSource("example", "repo")
    tasks, status, retry_after = source.discover()

    assert retry_after is None
    if interruptions == 3:
        assert calls == [1, 2, 2, 2]
        assert tasks == [] and status == "UNKNOWN"
        assert "page 2" in source.last_error and "after 3 attempts" in source.last_error
    else:
        assert calls == [1] + [2] * (interruptions + 1)
        assert status == "OK" and source.last_error is None
        assert [task.source_id for task in tasks] == [str(i) for i in range(1, 101)] + ["148"]


def test_syncing_closed_github_issue_retires_local_task_from_auto_selection(tmp_path):
    store = _store(tmp_path)
    try:
        task_id = store.upsert_task("ready", source="github", source_id="1")
        store.advance_task(task_id, Stage.IMPLEMENT)
        claim_id = store.acquire_claim(task_id, "worker-a")
        assert claim_id is not None
        store.add_candidate(task_id, "abc123", "fake", True)
        store.add_evidence(task_id, "abc123", EvidenceKind.VALIDATION, EvidenceStatus.PASSED)

        ids = sync_source(
            store,
            [DiscoveredTask("github", "1", "ready", eligible=False, state="CLOSED")],
        )

        task = store.get_task(task_id)
        assert ids == []
        assert task["stage"] == Stage.IMPLEMENT
        assert task["status"] == TaskStatus.BLOCKED
        assert Scheduler(store).decision(task_id).reason == "source closed"
        assert store.latest_candidate(task_id)["sha"] == "abc123"
        assert store.has_evidence(task_id, "abc123", EvidenceKind.VALIDATION)
        active_claim = store.conn.execute(
            "SELECT 1 FROM claims WHERE task_id=? AND active=1",
            (task_id,),
        ).fetchone()
        assert active_claim is None
        assert task_details(store, task_id)["source_reason"] == "source closed"
    finally:
        store.close()


def test_syncing_github_issue_without_required_label_retires_local_task(tmp_path):
    store = _store(tmp_path)
    try:
        task_id = store.upsert_task("ready", source="github", source_id="1")

        ids = sync_source(
            store,
            [DiscoveredTask("github", "1", "ready", eligible=False, labels=())],
        )

        assert ids == []
        assert store.get_task(task_id)["status"] == TaskStatus.BLOCKED
        assert Scheduler(store).decision(task_id).reason == "source no longer eligible"
        assert task_details(store, task_id)["source_reason"] == "source no longer eligible"
    finally:
        store.close()


def test_sync_materializes_deferred_dependency_before_linking_ready_child(tmp_path):
    store = _store(tmp_path)
    try:
        ids = sync_source(
            store,
            [
                DiscoveredTask(
                    "github",
                    "2",
                    "ready child",
                    labels=("stagemesh:ready",),
                    dependencies=("1",),
                ),
                DiscoveredTask(
                    "github",
                    "1",
                    "deferred dependency",
                    eligible=False,
                    labels=("stagemesh:deferred",),
                ),
            ],
        )

        assert ids == ["2"]
        assert store.get_task("1")["status"] == TaskStatus.BLOCKED
        assert Scheduler(store).decision("1").reason == "source no longer eligible"
        assert store.incomplete_dependencies("2") == ["1"]
        assert Scheduler(store).decision("2").reason == "waiting for 1"
    finally:
        store.close()


def test_sync_blocks_malformed_github_tasks_without_hiding_valid_work(tmp_path):
    store = _store(tmp_path)
    try:
        ids = sync_source(
            store,
            [
                DiscoveredTask(
                    "github",
                    "10",
                    "contradictory labels",
                    labels=("stagemesh:ready", "stagemesh:deferred"),
                ),
                DiscoveredTask(
                    "github",
                    "11",
                    "missing dependency",
                    labels=("stagemesh:ready",),
                    dependencies=("999",),
                ),
                DiscoveredTask(
                    "github",
                    "12",
                    "valid task",
                    labels=("stagemesh:ready",),
                ),
            ],
        )

        assert ids == ["12"]
        assert store.get_task("10")["status"] == TaskStatus.BLOCKED
        assert store.get_task("11")["status"] == TaskStatus.BLOCKED
        assert Scheduler(store).decision("12").reason == "eligible"
        contradictory = store.source_state("github", "10")
        missing = store.source_state("github", "11")
        assert contradictory["validation_errors"] == ["ready label conflicts with a blocked or deferred label"]
        assert missing["validation_errors"] == ["unknown dependency issue(s): #999"]
    finally:
        store.close()


def test_sync_accepts_a_dependency_already_known_in_the_durable_ledger(tmp_path):
    store = _store(tmp_path)
    try:
        dependency = store.upsert_task("landed prerequisite", source="github", source_id="248")
        store.advance_task(dependency, Stage.DONE)

        ids = sync_source(
            store,
            [
                DiscoveredTask(
                    "github",
                    "249",
                    "dependent work",
                    labels=("stagemesh:ready",),
                    dependencies=("248",),
                )
            ],
        )

        assert ids == ["249"]
        assert store.get_task("249")["status"] == TaskStatus.OPEN
        assert Scheduler(store).decision("249").reason == "eligible"
        assert store.source_state("github", "249").get("validation_errors") is None
    finally:
        store.close()


@pytest.mark.parametrize(
    "state,payload",
    [
        ("OPEN", {"eligible": False, "objective_root": True}),
        ("CLOSED", {"eligible": False}),
    ],
)
def test_sync_blocks_cache_only_dependency_without_a_durable_task(tmp_path, state, payload):
    store = _store(tmp_path)
    try:
        store.cache_source("github", "248", payload, state)

        ids = sync_source(
            store,
            [DiscoveredTask("github", "249", "dependent work", labels=("stagemesh:ready",), dependencies=("248",))],
        )

        assert ids == []
        assert store.get_task("248") is None  # Discovery or issue closure cannot invent a completed prerequisite.
        assert store.get_task("249")["status"] == TaskStatus.BLOCKED
        assert not Scheduler(store).decision("249").eligible
        assert store.source_state("github", "249")["validation_errors"] == ["unknown dependency issue(s): #248"]
    finally:
        store.close()


def test_sync_waits_for_a_known_unfinished_dependency_absent_from_the_current_scan(tmp_path):
    store = _store(tmp_path)
    try:
        dependency = store.upsert_task("unfinished prerequisite", source="github", source_id="248")

        ids = sync_source(
            store,
            [DiscoveredTask("github", "249", "dependent work", labels=("stagemesh:ready",), dependencies=("248",))],
        )

        assert ids == ["249"]
        assert store.incomplete_dependencies("249") == [dependency]
        assert Scheduler(store).decision("249").reason == "waiting for 248"
    finally:
        store.close()


@pytest.mark.parametrize(
    "prerequisite",
    [
        DiscoveredTask("github", "248", "objective", labels=("stagemesh:objective",)),
        DiscoveredTask("github", "248", "closed prerequisite", eligible=False, state="CLOSED"),
    ],
)
def test_sync_blocks_current_scan_dependency_that_will_not_have_a_task(tmp_path, prerequisite):
    store = _store(tmp_path)
    try:
        ids = sync_source(
            store,
            [
                DiscoveredTask("github", "249", "dependent work", labels=("stagemesh:ready",), dependencies=("248",)),
                prerequisite,
            ],
        )

        assert ids == []
        assert store.get_task("248") is None
        assert store.get_task("249")["status"] == TaskStatus.BLOCKED
        assert not Scheduler(store).decision("249").eligible
        assert store.source_state("github", "249")["validation_errors"] == ["unknown dependency issue(s): #248"]
    finally:
        store.close()


def test_sync_links_a_runnable_forward_reference_before_admitting_its_child(tmp_path):
    store = _store(tmp_path)
    try:
        ids = sync_source(
            store,
            [
                DiscoveredTask("github", "249", "dependent work", labels=("stagemesh:ready",), dependencies=("248",)),
                DiscoveredTask("github", "248", "runnable prerequisite", labels=("stagemesh:ready",)),
            ],
        )

        assert ids == ["249", "248"]
        assert store.incomplete_dependencies("249") == ["248"]
        assert Scheduler(store).decision("249").reason == "waiting for 248"
        assert Scheduler(store).decision("248").eligible
    finally:
        store.close()


@pytest.mark.parametrize("direct_execution", [False, True])
def test_historical_objective_dependency_needs_a_task_or_explicit_direct_execution(tmp_path, direct_execution):
    store = _store(tmp_path)
    try:
        store.save_objective("248", "historical objective", {"source": "github", "source_id": "248"})
        labels = ("stagemesh:ready", "stagemesh:direct-execution") if direct_execution else ("stagemesh:ready",)

        ids = sync_source(
            store,
            [
                DiscoveredTask("github", "249", "dependent work", labels=("stagemesh:ready",), dependencies=("248",)),
                DiscoveredTask("github", "248", "former objective", labels=labels),
            ],
        )

        assert not Scheduler(store).decision("249").eligible
        if direct_execution:
            assert ids == ["249", "248"]
            assert store.incomplete_dependencies("249") == ["248"]
            assert Scheduler(store).decision("248").eligible
        else:
            assert ids == []
            assert store.get_task("248") is None
            assert store.source_state("github", "249")["validation_errors"] == ["unknown dependency issue(s): #248"]
    finally:
        store.close()


def test_closed_github_sync_preserves_done_task(tmp_path):
    store = _store(tmp_path)
    try:
        task_id = store.upsert_task("done", source="github", source_id="1")
        store.advance_task(task_id, Stage.DONE)

        sync_source(
            store,
            [DiscoveredTask("github", "1", "done", eligible=False, state="CLOSED")],
        )

        task = store.get_task(task_id)
        assert task["stage"] == Stage.DONE
        assert task["status"] == TaskStatus.DONE
        assert Scheduler(store).decision(task_id).reason == "done"
    finally:
        store.close()


def test_reopened_github_issue_restores_source_retired_task(tmp_path):
    store = _store(tmp_path)
    try:
        task_id = store.upsert_task("ready", source="github", source_id="1")
        sync_source(
            store,
            [DiscoveredTask("github", "1", "ready", eligible=False, state="CLOSED")],
        )

        ids = sync_source(
            store,
            [DiscoveredTask("github", "1", "ready", labels=("stagemesh:ready",))],
        )

        assert ids == [task_id]
        assert store.get_task(task_id)["status"] == TaskStatus.OPEN
        assert Scheduler(store).decision(task_id).reason == "eligible"
        assert task_details(store, task_id)["source_reason"] is None
    finally:
        store.close()


def test_relabelled_github_issue_restores_source_retired_task(tmp_path):
    store = _store(tmp_path)
    try:
        task_id = store.upsert_task("ready", source="github", source_id="1")
        sync_source(
            store,
            [DiscoveredTask("github", "1", "ready", eligible=False, labels=())],
        )

        ids = sync_source(
            store,
            [DiscoveredTask("github", "1", "ready", labels=("stagemesh:ready",))],
        )

        assert ids == [task_id]
        assert store.get_task(task_id)["status"] == TaskStatus.OPEN
        assert Scheduler(store).decision(task_id).reason == "eligible"
        assert task_details(store, task_id)["source_reason"] is None
    finally:
        store.close()


def test_eligible_github_refresh_does_not_reopen_an_unrelated_operational_block(tmp_path):
    store = _store(tmp_path)
    try:
        ready = DiscoveredTask("github", "1", "ready", labels=("stagemesh:ready",))
        task_id = sync_source(store, [ready])[0]
        store.block_task(task_id)

        ids = sync_source(store, [ready])

        assert ids == [task_id]
        assert store.get_task(task_id)["status"] == TaskStatus.BLOCKED
        assert not [
            row
            for row in store.audit_events()
            if row["event_type"] == "task.source_restored"
        ]
    finally:
        store.close()


def test_ready_label_drift_is_recorded_and_reconciled(tmp_path):
    store = _store(tmp_path)
    try:
        ready = ("stagemesh:ready",)
        task_id = store.upsert_task("ready", source="github", source_id="1")
        sync_source(store, [DiscoveredTask("github", "1", "ready", labels=ready)])
        sync_source(store, [DiscoveredTask("github", "1", "ready", eligible=False, labels=())])

        assert store.get_task(task_id)["status"] == TaskStatus.BLOCKED
        ids = sync_source(store, [DiscoveredTask("github", "1", "ready", labels=ready)])

        assert ids == [task_id]
        assert store.get_task(task_id)["status"] == TaskStatus.OPEN
        statuses = [
            row["status"]
            for row in store.conn.execute(
                "SELECT status FROM source_events WHERE source='github' AND source_id='1' ORDER BY rowid"
            )
        ]
        assert [s for s in statuses if s.startswith("READY_")] == ["READY_REMOVED", "READY_RESTORED"]
    finally:
        store.close()


def test_task_source_label_filter_change_retires_previously_matching_issue(tmp_path):
    store = _store(tmp_path)
    try:
        task_id = store.upsert_task("old ready", source="github", source_id="1")
        source = ConfiguredGitHubTaskSource(
            "example",
            "repo",
            None,
            labels=("stagemesh:ready",),
        )
        source.source = _FakeIssueSource(
            [DiscoveredTask("github", "1", "old ready", labels=("bug",))]
        )

        ids = sync_source(store, source.discover())

        assert ids == []
        assert store.get_task(task_id)["status"] == TaskStatus.BLOCKED
        assert Scheduler(store).decision(task_id).reason == "source no longer eligible"
    finally:
        store.close()


def test_blocked_github_outbound_comment_is_bounded_deduped_and_preserves_labels(tmp_path):
    store = _store(tmp_path)
    transport = _RecordingGitHubTransport()
    try:
        sync = GitHubOutboundSync(store, GitHubClient("example", "repo", transport))
        event_id = sync.publish_blocked("7", "validation_gate " + "x" * 400)
        sync.publish_blocked("7", "validation_gate " + "x" * 400)

        event = store.conn.execute("SELECT * FROM source_events WHERE id=?", (event_id,)).fetchone()
        payload = json.loads(event["payload"])
        posts = [
            request
            for request in transport.requests
            if request[0] == "POST" and request[1].endswith("/comments")
        ]
        label_posts = [
            request
            for request in transport.requests
            if request[0] == "POST" and request[1].endswith("/labels")
        ]
        assert event["status"] == "OK"
        assert len(payload["reason"]) <= 200 and payload["reason"].endswith("...")
        assert len(posts) == 1
        assert label_posts == [
            ("POST", "/repos/example/repo/issues/7/labels", {"labels": [BLOCKED_OUTBOUND_LABEL]}),
            ("POST", "/repos/example/repo/issues/7/labels", {"labels": [BLOCKED_OUTBOUND_LABEL]}),
        ]
        assert posts[0][2] is not None
        assert "StageMesh blocked this task:" in str(posts[0][2]["body"])
        assert all(request[0] not in {"PATCH", "PUT", "DELETE"} for request in transport.requests)
        statuses = [
            json.loads(row["payload"])["comment"]
            for row in store.conn.execute("SELECT payload FROM source_events WHERE source_id='7' ORDER BY rowid")
        ]
        assert statuses == ["OK", "DUPLICATE"]
    finally:
        store.close()


def _store(tmp_path) -> Store:
    store = Store(tmp_path / "state.sqlite3")
    store.migrate()
    return store


class _JsonResponse:
    def __init__(self, payload, *, interrupted=False):
        self.payload = payload
        self.interrupted = interrupted

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        if self.interrupted:
            raise IncompleteRead(b"[{", 20)
        return json.dumps(self.payload).encode("utf-8")


class _RecordingGitHubTransport:
    def __init__(self):
        self.requests = []
        self.comments: list[dict[str, str]] = []

    def request(self, method: str, path: str, body: dict[str, object] | None = None):
        self.requests.append((method, path, body))
        if method == "GET" and path.split("?")[0].endswith("/comments"):
            return 200, {}, list(self.comments)
        if method == "POST" and path.endswith("/comments"):
            assert body is not None
            self.comments.append({"body": str(body["body"])})
            return 201, {}, {"id": len(self.comments)}
        if method == "POST" and path.endswith("/labels"):
            assert body is not None
            return 200, {}, [{"name": name} for name in body.get("labels", [])]
        if method == "PATCH":
            return 500, {}, {"message": "labels should not be patched"}
        return 500, {}, {"message": "unexpected request"}
