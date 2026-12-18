from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from stagemesh.capacity import CapacityKind
from stagemesh.config import ConfigValidationError, load_config
from stagemesh.coordinator import Coordinator
from stagemesh.domain import EvidenceKind, EvidenceStatus, ExecutionStatus, Stage
from stagemesh.execution import ExecutionResult
from stagemesh.git import GitWorkspace
from stagemesh.integration import Integrator
from stagemesh.persistence import Store
from stagemesh.provider_acceptance import (
    LiveProviderSmokeResult,
    provider_command_fingerprint,
    record_live_provider_acceptance,
)
from stagemesh.provider_pool import (
    IMPLEMENT,
    REVIEW,
    PooledExecutor,
    ProviderLog,
    ProviderPool,
    default_pools,
)
from stagemesh.providers import RuntimeCommandAdapter
from stagemesh.review import Reviewer
from stagemesh.workspaces import task_workspace

TASK = "TASK-1"
_BASE_REPO: Path | None = None


@pytest.fixture(scope="module", autouse=True)
def _base_repo(tmp_path_factory: pytest.TempPathFactory):
    """Build the identical synthetic base once; every test still gets a private copy."""
    global _BASE_REPO
    project = tmp_path_factory.mktemp("provider-pool-base") / "repo"
    project.mkdir()
    git = GitWorkspace(project)
    git.init_if_needed()
    git.run("config", "user.email", "t@example.invalid")
    git.run("config", "user.name", "T")
    (project / "docs").mkdir()
    (project / "docs" / "a.md").write_text("a\n", encoding="utf-8")
    git.commit_all("base")
    git.run("branch", "integration")
    _BASE_REPO = project
    try:
        yield
    finally:
        _BASE_REPO = None


@pytest.fixture(autouse=True)
def _skip_irrelevant_github_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """These synthetic repos have no remote; GitHub discovery is tested separately."""
    monkeypatch.setattr("stagemesh.config.detect_github_repository", lambda _project: None)


SCRIPT = (
    "import pathlib, sys\n"
    "mode = sys.argv[1]\n"
    "prompt = sys.stdin.read()\n"
    "if 'Review candidate' in prompt:\n"
    "    if mode == 'review-rate-limit':\n"
    "        sys.stderr.write('rate limit exceeded'); sys.exit(1)\n"
    "    if mode == 'weekly-limit':\n"
    "        sys.stderr.write(\"You've hit your weekly limit \\u00b7 resets 1am (America/Chicago)\"); sys.exit(1)\n"
    "    if mode == 'fenced-review':\n"
    "        print('```json\\n{\"decision\":\"PASS\"}\\n```'); sys.exit(0)\n"
    "    if mode == 'prose-review':\n"
    "        print('Review complete.\\n{\"decision\":\"PASS\",\"findings\":[]}\\nDone.'); sys.exit(0)\n"
    "    if mode == 'text-wrapper-review':\n"
    "        print('{\"text\":\"```json\\\\n{\\\\\"decision\\\\\":\\\\\"PASS\\\\\"}\\\\n```\"}'); sys.exit(0)\n"
    "    if mode == 'structured-wrapper-review':\n"
    "        print('{\"structured_output\":{\"decision\":\"PASS\",\"findings\":[]}}'); sys.exit(0)\n"
    "    if mode == 'progress-review':\n"
    "        print('Review in progress. I will inspect the candidate now.'); sys.exit(0)\n"
    "    if mode == 'fail-no-findings-review':\n"
    "        print('{\"decision\":\"FAIL\"}'); sys.exit(0)\n"
    "    if mode == 'malformed-review':\n"
    "        print('looks fine to me, approved'); sys.exit(0)\n"
    "    print('{\"decision\":\"PASS\"}'); sys.exit(0)\n"
    "if mode == 'payment-fail':\n"
    "    sys.stderr.write('API error (status 402 Payment Required): Grok Build usage balance exhausted'); sys.exit(1)\n"
    "if mode == 'auth-fail':\n"
    "    sys.stderr.write('authentication_error: not logged in'); sys.exit(1)\n"
    "if mode == 'weekly-limit':\n"
    "    sys.stderr.write(\"You've hit your weekly limit \\u00b7 resets 1am (America/Chicago)\"); sys.exit(1)\n"
    "if mode == 'impl-error':\n"
    "    sys.stderr.write('AssertionError: expected the capacity line once'); sys.exit(1)\n"
    "if mode == 'noop':\n"
    "    sys.exit(0)\n"
    "if mode == 'noop-output':\n"
    "    sys.stdout.write('provider says the requested change is already present api_token=private-provider-token\\n')\n"
    "    sys.stderr.write('no candidate diff produced Bearer private-bearer-token sk-private-prefix\\n')\n"
    "    sys.exit(0)\n"
    "if mode == 'sleep':\n"
    "    import time; time.sleep(30); sys.exit(0)\n"
    "pathlib.Path('docs/a.md').write_text('by ' + mode + ' ' + (sys.argv[2] if len(sys.argv) > 2 else '') + '\\n')\n"
)


def _provider_executables(root: Path, names: list[str]) -> dict[str, str]:
    """Run real synthetic provider subprocesses with separate executable file identities."""
    source = Path(sys._base_executable).resolve()
    binaries = root / "bin"
    binaries.mkdir(parents=True)
    (root / "pyvenv.cfg").write_text(f"home = {source.parent}\ninclude-system-site-packages = false\n", encoding="utf-8")
    if sys.platform == "win32":
        for dll in source.parent.glob("*.dll"):
            if dll.name.startswith(("python", "vcruntime")):
                shutil.copy2(dll, binaries / dll.name)
    else:
        libraries = Path(sys.base_exec_prefix) / "lib"
        if libraries.is_dir():
            (root / "lib").symlink_to(libraries, target_is_directory=True)
    return {
        name: str(shutil.copy2(source, binaries / f"provider-{index}{source.suffix}"))
        for index, name in enumerate(names)
    }


class Rig:
    def __init__(
        self,
        tmp_path: Path,
        modes: dict[str, str | None],
        pools: dict[str, tuple[str, ...]] | None = None,
        contract: dict | None = None,
        review_modes: dict[str, str] | None = None,
        implement_modes: dict[str, str] | None = None,
        *,
        distinct_executables: bool = False,
        **pool_kwargs,
    ):
        """modes: provider name -> behavior ('ok', 'auth-fail', 'review-rate-limit') or None for a missing CLI."""
        self.project = tmp_path / "repo"
        if _BASE_REPO is None:
            # Other test modules import this rig without activating this
            # module's fixture, so retain the standalone construction path.
            self.project.mkdir(parents=True)
            git = GitWorkspace(self.project)
            git.init_if_needed()
            git.run("config", "user.email", "t@example.invalid")
            git.run("config", "user.name", "T")
            (self.project / "docs").mkdir()
            (self.project / "docs" / "a.md").write_text("a\n", encoding="utf-8")
            git.commit_all("base")
            git.run("branch", "integration")
        else:
            shutil.copytree(_BASE_REPO, self.project)
        git = self.git = GitWorkspace(self.project)
        self.base = git.head()
        contracts = self.project / ".stagemesh" / "contracts"
        contracts.mkdir(parents=True)
        (contracts / f"{TASK}.json").write_text(
            json.dumps(
                contract
                or {
                    "objective": "docs only",
                    "allowed_files": ["docs/**"],
                    "required_tests": [{"name": "docs-static", "command": [sys.executable, "-c", "pass"]}],
                }
            ),
            encoding="utf-8",
        )
        script = tmp_path / "provider.py"
        script.write_text(SCRIPT, encoding="utf-8")
        executables = _provider_executables(tmp_path / "cli", list(modes)) if distinct_executables else {}

        def stage_command(stage_modes: dict[str, str] | None, name: str) -> tuple[str, ...] | None:
            return (executables.get(name, sys.executable), str(script), stage_modes[name], name) if stage_modes and name in stage_modes else None

        adapters = [
            RuntimeCommandAdapter(
                name,
                (executables.get(name, sys.executable), str(script), mode, name) if mode else ("stagemesh-no-such-cli-xyz",),
                implement_command=stage_command(implement_modes, name),
                review_command=stage_command(review_modes, name),
            )
            for name, mode in modes.items()
        ]
        self.log = ProviderLog(echo=False)
        self.pool = ProviderPool(
            adapters,
            pools or {IMPLEMENT: tuple(modes), REVIEW: tuple(modes)},
            require_independent=True,
            log=self.log,
            **pool_kwargs,
        )
        self.store = Store(self.project / ".stagemesh" / "stagemesh.sqlite3")
        self.store.migrate()
        self.store.upsert_task("t", source_id=TASK)
        self.coordinator = Coordinator(
            self.store,
            self.project,
            executor=PooledExecutor(self.pool),
            reviewer=Reviewer(require_independent=True, review_pool=self.pool),
            integrator=Integrator(integration_ref="refs/heads/integration", require_independent_review=True),
            require_independent_review=True,
        )

    def tick(self, count: int = 1) -> None:
        for _ in range(count):
            self.coordinator.tick()

    @property
    def stage(self) -> str:
        return self.store.get_task(TASK)["stage"]

    def ref(self, name: str) -> str:
        return self.git.run("rev-parse", name).stdout.strip()

    def text(self) -> str:
        return "\n".join(self.log.lines)

    def review_payload(self) -> dict:
        row = self.store.conn.execute(
            "SELECT payload FROM evidence WHERE kind=? ORDER BY created_at DESC", (EvidenceKind.REVIEW,)
        ).fetchone()
        return json.loads(row["payload"])


WEEKLY = "You've hit your weekly limit · resets 1am (America/Chicago)"


def test_weekly_limit_phrase_is_quota_not_an_implementation_defect() -> None:
    from stagemesh.execution import classify_failure

    is_cap, reason = classify_failure(1, stderr=WEEKLY)
    assert is_cap is True and reason == "quota_rate_limit"
    is_cap, reason = classify_failure(1, stderr="AssertionError: expected the capacity line once")
    assert is_cap is False and reason == "implementation_failure"
    is_cap, reason = classify_failure(1, stderr="the diff hit the file limit")
    assert is_cap is False and reason == "implementation_failure"


def test_http_402_usage_exhaustion_is_quota_but_real_auth_failures_stay_auth() -> None:
    from stagemesh.execution import classify_failure

    wrapped = "authentication wrapper: request failed\nAPI error (status 402 Payment Required): Grok Build usage balance exhausted"
    assert classify_failure(1, stderr=wrapped) == (True, "quota_rate_limit")
    assert classify_failure(1, stderr="401 Unauthorized: invalid api key") == (True, "authentication_failure")
    assert classify_failure(1, stderr="403 Forbidden") == (True, "authentication_failure")
    assert classify_failure(1, stderr="authentication_error: not logged in") == (True, "authentication_failure")


def test_payment_exhaustion_classifier_is_bounded_for_verbose_output() -> None:
    # Run in a child so a regex regression fails promptly instead of hanging the gate.
    script = r"""
from stagemesh.execution import classify_failure

banner = 'provider diagnostic line\n' * 10000
cases = [
    ('', 'AssertionError: mismatch', (False, 'implementation_failure')),
    ('', 'authentication_error: not logged in', (True, 'authentication_failure')),
    ('402 Payment Required\n', 'authentication_error', (True, 'authentication_failure')),
    ('usage balance exhausted\n', 'authentication_error', (True, 'authentication_failure')),
    ('authentication wrapper\n', '402 Payment Required: usage balance exhausted',
     (True, 'quota_rate_limit')),
    ('usage balance exhausted\n', 'authentication wrapper: 402 Payment Required',
     (True, 'quota_rate_limit')),
]
for prefix, error, expected in cases:
    assert classify_failure(1, stdout=prefix + banner, stderr=error) == expected
"""
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1] / "src",
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )


def test_weekly_limit_falls_through_to_the_next_provider_without_naming_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"provider-a": "weekly-limit", "provider-b": "ok"}, pools={IMPLEMENT: ("provider-a", "provider-b"), REVIEW: ("provider-b",)})

    rig.tick(2)

    candidate = rig.store.latest_candidate(TASK)
    assert candidate["produced_by"] == "provider-b"
    assert "fallback: provider-a failed (quota_rate_limit) -> trying provider-b" in rig.text()
    failure = json.loads(rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type='provider.failure'").fetchone()["payload"])
    assert failure["provider"] == "provider-a" and failure["reason"] == "quota_rate_limit"
    assert "You've hit your weekly limit" in failure["provider_output"]
    assert "resets 1am" in failure["provider_output"]
    assert "resets 1am" in failure["retry_after"]
    assert failure["next_provider"] == "provider-b"
    assert rig.store.task_remediation_count(TASK, "IMPLEMENT") == 0
    assert rig.store.latest_candidate(TASK)["sha"]


def test_every_provider_weekly_limit_is_one_capacity_result(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"provider-a": "weekly-limit", "provider-b": "weekly-limit"})

    progressed = rig.coordinator.tick()
    assert progressed == 1  # plan
    progressed = rig.coordinator.tick()
    assert progressed == 0
    assert rig.store.latest_candidate(TASK) is None
    assert rig.stage == Stage.IMPLEMENT
    events = [json.loads(r["payload"]) for r in rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type='task.capacity_failure'")]
    assert len(events) == 1
    assert events[0]["reason"].startswith("all_implementation_providers_failed")
    assert "provider-a" in events[0]["reason"] and "provider-b" in events[0]["reason"]
    assert rig.store.task_remediation_count(TASK, "IMPLEMENT") == 0
    # cooled down: another tick does not call them again
    rig.coordinator.tick()
    assert rig.store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2


def test_ordinary_implementation_error_does_not_skip_to_the_next_provider(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"provider-a": "impl-error", "provider-b": "ok"})

    rig.tick(2)

    assert rig.store.latest_candidate(TASK) is None
    assert "trying provider-b" not in rig.text()
    assert "final implementation provider: provider-a" in rig.text()
    assert not rig.store.conn.execute("SELECT 1 FROM audit_events WHERE event_type='task.capacity_failure'").fetchone()


def test_review_weekly_limit_falls_through_to_the_next_reviewer(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"provider-a": "ok", "provider-b": "weekly-limit", "provider-c": "ok"},
        pools={IMPLEMENT: ("provider-a",), REVIEW: ("provider-b", "provider-c")},
    )

    rig.tick(4)

    payload = rig.review_payload()
    assert payload["review_provider"] == "provider-c"
    assert "fallback: provider-b failed (quota_rate_limit) -> trying provider-c" in rig.text()


def test_implementation_falls_back_through_the_pool_automatically(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"codex": None, "claude": "auth-fail", "grok": "ok"})

    rig.tick(2)  # PLAN->IMPLEMENT, then implementation with fallback

    candidate = rig.store.latest_candidate(TASK)
    assert candidate["produced_by"] == "grok" and rig.stage == Stage.VALIDATE
    text = rig.text()
    assert "provider pool considered: codex, claude, grok" in text
    assert "skipped codex: cli_not_installed" in text
    assert "fallback: claude failed (authentication_failure) -> trying grok" in text
    assert "final implementation provider: grok" in text and candidate["sha"] in text
    failures = rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type='provider.failure'").fetchall()
    assert [json.loads(r["payload"])["provider"] for r in failures] == ["claude"]


def test_same_provider_with_distinct_stage_commands_satisfies_independent_review_preflight(tmp_path: Path) -> None:
    store = Store(tmp_path / "pool.sqlite3")
    store.migrate()
    try:
        adapter = RuntimeCommandAdapter(
            "codex",
            (sys.executable, "default"),
            implement_command=(sys.executable, "codex", "--model", "implementation-model"),
            review_command=(sys.executable, "codex", "--model", "review-model"),
        )
        pool = ProviderPool(
            [adapter],
            {IMPLEMENT: ("codex",), REVIEW: ("codex",)},
            require_independent=True,
            log=ProviderLog(echo=False),
        )
        ok, diagnostic, _, _ = pool.preflight(store)
        assert ok is True, diagnostic
    finally:
        store.close()


def test_local_window_integrates_after_one_independent_review_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stagemesh.cli import main
    from stagemesh.fast_forward import landing_evidence_problem
    from stagemesh.review import independent_review_verified

    rig = Rig(tmp_path, {"alpha": "ok"})
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    command = f'"{sys.executable}" "{tmp_path / "provider.py"}"'
    (rig.project / ".stagemesh" / "config.json").write_text(json.dumps({
        "integration_ref": "refs/heads/integration",
        "providers": {"alpha": {"command": f"{command} implement-model alpha",
                                "review_command": f"{command} review-model alpha"}},
        "authorization": {"unattended_providers": ["alpha"]},
        "routing": {"pools": {"IMPLEMENT": ["alpha"], "REVIEW": ["alpha"]}, "require_independent_review": True},
    }), encoding="utf-8")

    assert main(["--project", str(rig.project), "run-window", "--tasks", TASK, "--integration", "local",
                 "--no-pr", "--max-tasks", "1", "--duration", "2m", "--no-progress"]) == 0

    candidate = rig.store.latest_candidate(TASK)["sha"]
    assert rig.stage == Stage.DONE
    assert rig.ref("integration") == candidate != rig.base
    [review] = list(rig.store.conn.execute("SELECT payload FROM evidence WHERE kind='REVIEW' AND status='PASSED'"))
    payload = json.loads(review["payload"])
    assert payload["local_single_review"] is True and independent_review_verified(payload)
    assert landing_evidence_problem(rig.store, TASK, candidate, rig.project) == "hosted_landing_requires_separate_reviews"


def test_same_provider_with_same_stage_command_is_not_independent(tmp_path: Path) -> None:
    store = Store(tmp_path / "pool.sqlite3")
    store.migrate()
    try:
        command = (sys.executable, "codex", "--model", "same-model")
        adapter = RuntimeCommandAdapter(
            "codex",
            command,
            implement_command=command,
            review_command=command,
        )
        pool = ProviderPool(
            [adapter],
            {IMPLEMENT: ("codex",), REVIEW: ("codex",)},
            require_independent=True,
            log=ProviderLog(echo=False),
        )
        ok, diagnostic, _, _ = pool.preflight(store)
        assert ok is False
        assert "not_independent" in diagnostic
    finally:
        store.close()


def test_task_completes_with_one_implementer_and_a_distinct_reviewer_without_touching_main(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"codex": None, "claude": "ok", "grok": "ok"})
    main_before = rig.ref("HEAD")

    rig.tick(2)  # implement

    assert rig.store.latest_candidate(TASK)["produced_by"] == "claude"
    worktree = task_workspace(rig.project, TASK)
    assert worktree.exists() and worktree != rig.project
    assert rig.ref("HEAD") == main_before and rig.ref("refs/heads/integration") == rig.base  # nothing integrated yet
    assert (rig.project / "docs" / "a.md").read_text(encoding="utf-8") == "a\n"  # checkout untouched
    assert "isolated worktree" in rig.text() and str(worktree) in rig.text()

    rig.tick(3)  # validate, review, integrate

    assert rig.stage == Stage.DONE
    payload = rig.review_payload()
    assert payload["implementer_provider"] == "claude" and payload["review_provider"] == "grok"
    assert payload["independent_reviewer"] is True
    assert "skipped claude: not_independent: uses the implementation command identity" in rig.text()
    assert rig.ref("refs/heads/integration") == rig.store.latest_candidate(TASK)["sha"]


def test_review_falls_back_to_the_next_independent_provider(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"codex": "ok", "claude": "review-rate-limit", "grok": "ok"},
        pools={IMPLEMENT: ("codex",), REVIEW: ("claude", "grok")},
    )
    rig.tick(4)  # plan, implement, validate, review

    payload = rig.review_payload()
    assert payload["review_provider"] == "grok" and payload["independent_reviewer"] is True
    text = rig.text()
    assert "fallback: claude failed (quota_rate_limit) -> trying grok" in text
    assert "final review provider: grok" in text


def test_review_recheck_prefers_the_provider_that_raised_the_open_finding(
    tmp_path: Path,
) -> None:
    rig = Rig(
        tmp_path,
        {"codex": "ok", "claude": "ok", "grok": "ok"},
        pools={IMPLEMENT: ("claude",), REVIEW: ("grok", "codex")},
    )

    adapter, verdicts = rig.pool.review_adapter(
        rig.store,
        TASK,
        "a" * 40,
        "claude",
        preferred_providers=("codex",),
    )

    assert adapter is not None
    assert [item.name for item in adapter.adapters] == ["codex", "grok"]
    assert all(verdict.eligible for verdict in verdicts)


def test_grok_can_implement_and_is_skipped_from_reviewing_its_own_candidate(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"codex": "ok", "claude": "ok", "grok": "ok"},
        pools={IMPLEMENT: ("grok", "codex"), REVIEW: ("grok", "claude")},
    )

    rig.tick(4)  # plan, implement, validate, review

    assert rig.store.latest_candidate(TASK)["produced_by"] == "grok"
    payload = rig.review_payload()
    assert payload["implementer_provider"] == "grok"
    assert payload["review_provider"] == "claude"
    assert payload["independent_reviewer"] is True
    text = rig.text()
    assert "selected implementation provider grok" in text
    assert "skipped grok: not_independent: uses the implementation command identity" in text
    assert "selected review provider claude" in text


def test_grok_can_be_selected_as_an_independent_reviewer(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"codex": "ok", "claude": "ok", "grok": "ok"},
        pools={IMPLEMENT: ("codex",), REVIEW: ("grok", "claude")},
    )

    rig.tick(4)  # plan, implement, validate, review

    payload = rig.review_payload()
    assert rig.store.latest_candidate(TASK)["produced_by"] == "codex"
    assert payload["review_provider"] == "grok"
    assert payload["independent_reviewer"] is True
    assert "selected review provider grok" in rig.text()


def test_fenced_json_review_output_is_accepted_without_fallback(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"codex": "ok", "claude": "fenced-review", "grok": "ok"},
        pools={IMPLEMENT: ("codex",), REVIEW: ("claude", "grok")},
    )

    rig.tick(4)  # plan, implement, validate, review

    payload = rig.review_payload()
    assert payload["review_provider"] == "claude"
    assert payload["independent_reviewer"] is True
    assert payload["review_response"].startswith("```json")
    assert "final review provider: claude" in rig.text()
    assert "fallback: claude failed (malformed_review_output)" not in rig.text()


@pytest.mark.parametrize("mode", ["prose-review", "text-wrapper-review", "structured-wrapper-review"])
def test_wrapped_json_review_output_is_accepted_without_fallback(tmp_path: Path, mode: str) -> None:
    rig = Rig(
        tmp_path,
        {"codex": "ok", "grok": mode, "claude": "ok"},
        pools={IMPLEMENT: ("codex",), REVIEW: ("grok", "claude")},
    )

    rig.tick(4)  # plan, implement, validate, review

    payload = rig.review_payload()
    assert payload["review_provider"] == "grok"
    assert payload["independent_reviewer"] is True
    assert "final review provider: grok" in rig.text()
    assert "fallback: grok failed (malformed_review_output)" not in rig.text()


def test_malformed_review_output_records_excerpt_and_falls_back(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"codex": "ok", "grok": "malformed-review", "claude": "ok"},
        pools={IMPLEMENT: ("codex",), REVIEW: ("grok", "claude")},
    )

    rig.tick(4)  # plan, implement, validate, review

    payload = rig.review_payload()
    assert payload["review_provider"] == "claude"
    assert "fallback: grok failed (malformed_review_output) -> trying claude" in rig.text()
    failure = json.loads(
        rig.store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type='provider.failure' AND payload LIKE '%malformed_review_output%'"
        ).fetchone()["payload"]
    )
    assert failure["provider"] == "grok"
    assert failure["reason"] == "malformed_review_output"
    assert "looks fine to me" in failure["provider_output"]


def test_operator_json_exposes_provider_selection_timeline(tmp_path: Path) -> None:
    import contextlib
    import io

    import stagemesh.cli as cli_module

    rig = Rig(
        tmp_path,
        {"codex": "ok", "claude": "ok", "grok": "ok"},
        pools={IMPLEMENT: ("grok", "codex"), REVIEW: ("claude", "grok")},
        policy="weighted",
        weights={"grok": 2},
    )
    rig.tick(4)
    rig.store.close()

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(rig.project), "operator", "--json"])

    assert code == 0
    data = json.loads(out.getvalue())
    section = next(section for section in data["sections"] if section["name"] == "Provider Selections")
    assert {row["stage"] for row in section["rows"]} >= {IMPLEMENT, REVIEW}
    implementation = next(row for row in section["rows"] if row["stage"] == IMPLEMENT)
    assert implementation["policy"] == "weighted"
    assert implementation["order"][0] == "grok"
    assert any(
        "provider_selection task=TASK-1 stage=IMPLEMENT policy=weighted" in line
        for line in data["lines"]
    )


def test_refuses_clearly_when_only_the_implementer_is_available(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"codex": None, "claude": "ok", "grok": None})

    ok, diagnostic, _, _ = rig.pool.preflight(rig.store)
    assert ok is False
    assert "independent review is required but cannot be satisfied" in diagnostic
    for provider in ("codex", "claude", "grok"):
        assert provider in diagnostic
    assert "cli_not_installed" in diagnostic and "not_independent" in diagnostic

    rig.tick(4)  # plan, implement, validate, review attempt
    assert rig.stage == Stage.REVIEW
    payload = rig.review_payload()
    assert payload["review_infrastructure_failure"] == "independent_review_unavailable"
    reasons = {c["provider"]: c["reason"] for c in payload["review_providers_considered"]}
    assert set(reasons) == {"codex", "claude", "grok"} and reasons["claude"].startswith("not_independent")
    assert "REFUSED: independent review cannot be satisfied" in rig.text()
    status = rig.store.conn.execute("SELECT status FROM evidence WHERE kind=?", (EvidenceKind.REVIEW,)).fetchone()["status"]
    assert status == EvidenceStatus.CAPACITY


def test_no_implementation_provider_available_lists_every_provider(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"codex": None, "claude": None, "grok": None})
    result = rig.coordinator.executor.run(rig.store, TASK, None, rig.project)
    assert result.status is ExecutionStatus.FAILED and result.capacity_failure
    for provider in ("codex", "claude", "grok"):
        assert f"{provider}: cli_not_installed" in result.failure_reason
    assert rig.pool.preflight(rig.store)[0] is False


def test_agy_requires_explicit_project_scoped_settings_for_unattended_work(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("stagemesh.providers.shutil.which", lambda executable: f"/tools/{executable}")
    store = Store(tmp_path / "state.sqlite3")
    store.migrate()
    try:
        unsafe_default = RuntimeCommandAdapter("agy", ("agy", "--mode", "accept-edits", "--sandbox"))
        configured = RuntimeCommandAdapter("agy", ("agy", "--settings", "project-settings.json"))

        assert unsafe_default.check_stage_capacity("code") == CapacityKind.PERMISSION
        verdict = ProviderPool(
            [unsafe_default],
            {IMPLEMENT: ("agy",), REVIEW: ("agy",)},
            require_independent=False,
            log=ProviderLog(echo=False),
        ).evaluate(store, IMPLEMENT)[0]
        assert verdict.eligible is False
        assert "project-scoped --settings" in verdict.reason
        assert configured.check_stage_capacity("code") == CapacityKind.AVAILABLE
    finally:
        store.close()


def test_concurrent_implementation_tasks_reserve_different_providers(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    db = tmp_path / "stagemesh.sqlite3"
    store = Store(db)
    store.migrate()
    store.close()

    selected: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    class WaitingAdapter(RuntimeCommandAdapter):
        def check_capacity(self) -> str:
            return CapacityKind.AVAILABLE

        def execute(self, store: Store, task_id: str, claim_id: str | None, project: Path) -> ExecutionResult:
            with lock:
                selected.append(self.name)
            barrier.wait(timeout=10)
            return ExecutionResult(ExecutionStatus.SUCCEEDED, candidate_sha=f"{self.name}-{task_id}")

    active_selections: dict[tuple[str, str], int] = {}
    selection_lock = threading.Lock()
    logs: list[ProviderLog] = []

    def make_pool() -> ProviderPool:
        log = ProviderLog(echo=False)
        logs.append(log)
        return ProviderPool(
            [WaitingAdapter("codex", (sys.executable,)), WaitingAdapter("grok", (sys.executable,))],
            {IMPLEMENT: ("codex", "grok"), REVIEW: ("codex", "grok")},
            require_independent=False,
            log=log,
            active_selections=active_selections,
            selection_lock=selection_lock,
        )

    def run(task_id: str) -> None:
        task_store = Store(db)
        task_store.migrate()
        try:
            result = PooledExecutor(make_pool()).run(task_store, task_id, None, project)
            assert result.status is ExecutionStatus.SUCCEEDED
        except BaseException as exc:  # noqa: BLE001 - thread exceptions must fail the assertion below
            errors.append(exc)
        finally:
            task_store.close()

    threads = [threading.Thread(target=run, args=(task_id,)) for task_id in ("TASK-A", "TASK-B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert sorted(selected) == ["codex", "grok"]
    text = [line for log in logs for line in log.lines]
    assert any("selected implementation provider codex" in line for line in text)
    assert any("selected implementation provider grok" in line for line in text)


def test_live_acceptance_failure_makes_configured_provider_ineligible(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"provider-a": "ok", "provider-b": "ok"})
    rig.pool.require_live_acceptance = True
    record_live_provider_acceptance(
        rig.store,
        LiveProviderSmokeResult(
            "FAIL",
            "provider-a",
            ExecutionStatus.FAILED,
            None,
            False,
            True,
            False,
            False,
            True,
            True,
            "provider_timeout",
        ),
    )
    record_live_provider_acceptance(
        rig.store,
        LiveProviderSmokeResult(
            "PASS",
            "provider-b",
            ExecutionStatus.SUCCEEDED,
            "abc",
            True,
            True,
            True,
            True,
            True,
            True,
            None,
            command_fingerprints={stage: provider_command_fingerprint(rig.pool.adapters["provider-b"], stage) for stage in ("code", "review")},
        ),
    )

    verdicts = {v.provider: v for v in rig.pool.evaluate(rig.store, IMPLEMENT, TASK)}

    assert verdicts["provider-a"].eligible is False
    assert verdicts["provider-a"].reason == "live_acceptance_failed: provider_timeout"
    assert verdicts["provider-b"].eligible is True


def _live_result(provider: str, passed: bool, adapter=None) -> LiveProviderSmokeResult:
    return LiveProviderSmokeResult(
        status="PASS" if passed else "FAIL",
        provider=provider,
        execution_status=ExecutionStatus.SUCCEEDED if passed else ExecutionStatus.FAILED,
        candidate_sha="abc" if passed else None,
        file_ok=passed,
        implementation_checked=True,
        review_checked=True,
        implementation_ready=passed,
        review_ready=passed,
        review_json_ok=passed,
        failure_reason=None if passed else "provider_timeout",
        command_fingerprints={} if adapter is None else {
            stage: provider_command_fingerprint(adapter, stage) for stage in ("code", "review")
        },
    )


def _verdicts(rig: Rig, stage: str = IMPLEMENT) -> dict:
    return {v.provider: v for v in rig.pool.evaluate(rig.store, stage, TASK)}


def test_live_acceptance_is_ignored_unless_the_pool_is_asked_to_check_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"provider-a": "ok", "provider-b": "ok"})
    record_live_provider_acceptance(rig.store, _live_result("provider-a", False))

    verdicts = _verdicts(rig)

    assert verdicts["provider-a"].eligible is True and verdicts["provider-b"].eligible is True  # default: no live-acceptance gate


def test_default_queue_mode_skips_only_a_recorded_live_failure_and_keeps_never_checked_providers(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"failed": "ok", "unproven": "ok", "proven": "ok"}, require_live_acceptance=True, block_unproven=False)
    record_live_provider_acceptance(rig.store, _live_result("failed", False))
    record_live_provider_acceptance(rig.store, _live_result("proven", True, rig.pool.adapters["proven"]))

    verdicts = _verdicts(rig)

    assert verdicts["failed"].eligible is False and verdicts["failed"].reason == "live_acceptance_failed: provider_timeout"
    assert verdicts["unproven"].eligible is True  # never running the live check is not, by itself, a reason to block queue work
    assert verdicts["proven"].eligible is True


@pytest.mark.parametrize(
    ("block_unproven", "review_eligible"),
    [(False, True), (True, False)],
)
def test_implementation_only_failure_does_not_poison_review_routing(
    tmp_path: Path,
    block_unproven: bool,
    review_eligible: bool,
) -> None:
    rig = Rig(
        tmp_path,
        {"grok": "ok"},
        require_live_acceptance=True,
        block_unproven=block_unproven,
    )
    record_live_provider_acceptance(
        rig.store,
        LiveProviderSmokeResult(
            status="FAIL",
            provider="grok",
            execution_status=ExecutionStatus.FAILED,
            candidate_sha=None,
            file_ok=False,
            implementation_checked=True,
            review_checked=False,
            implementation_ready=False,
            review_ready=True,
            review_json_ok=False,
            failure_reason="no_implementation_change",
        ),
    )

    implementation = _verdicts(rig, IMPLEMENT)["grok"]
    review = _verdicts(rig, REVIEW)["grok"]

    assert implementation.eligible is False
    assert implementation.reason == "live_acceptance_failed: no_implementation_change"
    assert review.eligible is review_eligible
    if not review_eligible:
        assert review.reason.startswith("live_acceptance_unproven: the latest check did not exercise review")


def test_required_mode_refuses_a_provider_with_no_passing_live_check_and_says_what_to_run(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"failed": "ok", "unproven": "ok", "proven": "ok"}, require_live_acceptance=True, block_unproven=True)
    record_live_provider_acceptance(rig.store, _live_result("failed", False))
    record_live_provider_acceptance(rig.store, _live_result("proven", True, rig.pool.adapters["proven"]))

    verdicts = _verdicts(rig)

    assert verdicts["unproven"].eligible is False
    assert verdicts["unproven"].reason.startswith("live_acceptance_unproven")
    assert "provider-acceptance --live --provider unproven" in verdicts["unproven"].reason
    assert verdicts["failed"].eligible is False and verdicts["failed"].reason.startswith("live_acceptance_failed")
    assert verdicts["proven"].eligible is True


def test_required_mode_fails_closed_when_no_provider_has_a_passing_live_check(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"provider-a": "ok"}, require_live_acceptance=True, block_unproven=True)

    available, reason, impl, _review = rig.pool.preflight(rig.store)

    assert available is False
    assert "live_acceptance_unproven" in reason and "live_acceptance_unproven" in impl[0].reason  # the refusal names live acceptance, not an unavailable command


@pytest.mark.parametrize("block_unproven", [False, True])
def test_cooldown_and_missing_cli_still_apply_and_are_named_differently_from_live_acceptance(tmp_path: Path, block_unproven: bool) -> None:
    rig = Rig(
        tmp_path,
        {"cooling": "ok", "ghost": None, "fine": "ok"},
        require_live_acceptance=True,
        block_unproven=block_unproven,
    )
    for name in ("cooling", "fine"):
        record_live_provider_acceptance(rig.store, _live_result(name, True, rig.pool.adapters[name]))
    rig.pool.record_failure(rig.store, IMPLEMENT, TASK, "cooling", "quota_rate_limit")

    verdicts = _verdicts(rig)

    assert verdicts["cooling"].eligible is False and verdicts["cooling"].reason.startswith("provider_cooldown")
    assert verdicts["ghost"].eligible is False and not verdicts["ghost"].reason.startswith("live_acceptance")
    assert verdicts["fine"].eligible is True


def test_capacity_failure_cools_provider_across_tasks_for_the_same_stage(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"codex": "ok", "claude": "ok"})
    rig.pool.record_failure(rig.store, IMPLEMENT, TASK, "codex", "quota_rate_limit")

    same = {v.provider: v for v in rig.pool.evaluate(rig.store, IMPLEMENT, TASK)}
    other = {v.provider: v for v in rig.pool.evaluate(rig.store, IMPLEMENT, "OTHER-TASK")}

    assert not same["codex"].eligible and same["codex"].reason.startswith("provider_cooldown: quota_rate_limit")
    assert "cooldown 21600s" in same["codex"].reason
    assert not other["codex"].eligible and other["codex"].reason.startswith("provider_cooldown: quota_rate_limit")
    assert same["claude"].eligible and other["claude"].eligible
    assert all(v.eligible for v in rig.pool.evaluate(rig.store, REVIEW, TASK))


def test_review_stage_preflight_ignores_implementation_cooldown(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"codex": "ok", "claude": "ok", "grok": "ok"})
    for provider in ("codex", "claude", "grok"):
        rig.pool.record_failure(rig.store, IMPLEMENT, TASK, provider, "provider_timeout")

    ok, diagnostic, impl, review = rig.pool.preflight_stage(rig.store, REVIEW, TASK, implementer="grok")

    assert rig.pool.preflight(rig.store, TASK)[0] is False
    assert ok is True and diagnostic == ""
    assert not any(verdict.eligible for verdict in impl)
    assert any(verdict.provider != "grok" and verdict.eligible for verdict in review)


@pytest.mark.parametrize(
    "reason",
    [
        "malformed_review_output",
        "capability_evidence_missing: review-skill",
        "capability_policy_violation: unexpected tool",
        "provider_event_response_missing",
    ],
)
def test_review_output_and_capability_evidence_failures_do_not_cool_provider(
    tmp_path: Path, reason: str
) -> None:
    rig = Rig(tmp_path, {"codex": "ok", "claude": "ok", "grok": "ok"})
    rig.pool.record_failure(rig.store, REVIEW, TASK, "claude", reason)

    same = {v.provider: v for v in rig.pool.evaluate(rig.store, REVIEW, TASK, implementer="codex")}
    other = {v.provider: v for v in rig.pool.evaluate(rig.store, REVIEW, "OTHER-TASK", implementer="codex")}

    assert same["claude"].eligible
    assert other["claude"].eligible


def test_default_pools_try_routed_provider_first_then_every_other_provider() -> None:
    pools = default_pools(["claude", "codex", "grok"], {"IMPLEMENT": "claude"}, {})
    assert pools == {"IMPLEMENT": ("claude", "codex", "grok"), "REVIEW": ("codex", "claude", "grok")}
    assert default_pools(["claude", "codex", "grok"], {"REVIEW": "codex"}, {"IMPLEMENT": ("grok",)})["IMPLEMENT"] == ("grok",)


def test_explicit_pools_are_exact_provider_lists() -> None:
    pools = default_pools(["claude", "codex", "grok"], {}, {IMPLEMENT: ("claude", "grok"), REVIEW: ("grok", "claude")})

    assert pools[IMPLEMENT] == ("claude", "grok")
    assert pools[REVIEW] == ("grok", "claude")


def test_routing_pools_config_is_validated(tmp_path: Path) -> None:
    runtime = tmp_path / ".stagemesh"
    runtime.mkdir()
    config = runtime / "config.json"
    config.write_text(
        json.dumps({"routing": {"pools": {"IMPLEMENT": ["codex", "claude"], "REVIEW": ["grok"]}}}), encoding="utf-8"
    )
    assert load_config(tmp_path).provider_pools == {"IMPLEMENT": ("codex", "claude"), "REVIEW": ("grok",)}
    for bad in ({"VALIDATE": ["codex"]}, {"IMPLEMENT": []}, {"IMPLEMENT": ["codex", "codex"]}):
        config.write_text(json.dumps({"routing": {"pools": bad}}), encoding="utf-8")
        with pytest.raises(ConfigValidationError):
            load_config(tmp_path)


def test_grok_provider_pool_example_config_loads() -> None:
    example = (
        Path(__file__).resolve().parents[1]
        / "docs"
        / "examples"
        / "grok-provider-pools.config.json"
    )
    config = load_config(example.parent, config_path=example)
    assert config.provider_pools[IMPLEMENT] == ("grok", "codex", "claude")
    assert config.provider_pools[REVIEW] == ("claude", "grok", "codex")
    assert config.provider_specs["grok"].capabilities == frozenset({IMPLEMENT, REVIEW})
    assert config.provider_selection_policy == "weighted"
    assert config.provider_weights["grok"] == 2


def test_cli_refuses_at_startup_when_only_the_implementer_is_available(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import stagemesh.cli as cli_module

    rig = Rig(tmp_path, {"codex": "ok"})
    rig.store.close()
    script = tmp_path / "provider.py"
    only = f'"{sys.executable}" "{script}" ok claude'
    missing = "stagemesh-no-such-cli-xyz"
    (rig.project / ".stagemesh" / "config.json").write_text(
        json.dumps({"providers": {"codex": missing, "claude": only, "grok": missing, "agy": missing}, "routing": {"mode": "STAGED"}}),
        encoding="utf-8",
    )

    code = cli_module.main(["--project", str(rig.project), "continue", "--task", TASK])

    err = capsys.readouterr().err
    assert code == 2
    assert "independent review is required but cannot be satisfied" in err
    for provider in ("codex", "claude", "grok", "agy"):
        assert provider in err
    assert "cli_not_installed" in err
    assert Store(rig.project / ".stagemesh" / "stagemesh.sqlite3").latest_candidate(TASK) is None  # nothing ran


def _no_progress_events(rig: Rig) -> list[dict]:
    return [
        json.loads(row["payload"])
        for row in rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type='provider.no_progress' ORDER BY created_at, rowid")
    ]


def test_noop_provider_falls_through_when_the_task_is_still_unresolved(tmp_path: Path) -> None:
    """Real Task #158 shape: provider A exits 0 with no diff and the objective is not proven satisfied."""
    rig = Rig(
        tmp_path,
        {"provider-a": "noop", "provider-b": "ok"},
        pools={IMPLEMENT: ("provider-a", "provider-b"), REVIEW: ("provider-b",)},
    )

    rig.tick(2)

    candidate = rig.store.latest_candidate(TASK)
    assert candidate is not None and candidate["produced_by"] == "provider-b"
    assert "final implementation provider: provider-a" not in rig.text()
    assert "made no progress (no_implementation_change; task unresolved) -> trying provider-b" in rig.text()
    events = _no_progress_events(rig)
    assert events[0]["provider"] == "provider-a"
    assert events[0]["result"] == "no_implementation_change"
    assert events[0]["task_unresolved"] is True
    assert events[0]["next_provider"] == "provider-b"
    assert events[0]["task_id"] == TASK
    assert rig.store.task_remediation_count(TASK, "IMPLEMENT") == 0
    assert "--provider" not in rig.text()


def test_noop_completes_when_acceptance_gates_already_pass_on_the_baseline(tmp_path: Path) -> None:
    gate = [sys.executable, "-c", "from pathlib import Path; assert Path('docs/a.md').read_text(encoding='utf-8')=='done\\n'"]
    rig = Rig(
        tmp_path,
        {"provider-a": "noop", "provider-b": "ok"},
        pools={IMPLEMENT: ("provider-a", "provider-b"), REVIEW: ("provider-b",)},
        contract={
            "objective": "docs already say done",
            "allowed_files": ["docs/**"],
            "acceptance_criteria": ["docs-already-done"],
            "required_tests": [{"name": "docs-already-done", "command": gate}],
        },
    )
    (rig.project / "docs" / "a.md").write_text("done\n", encoding="utf-8")
    rig.git.commit_all("objective already present")

    rig.tick(2)

    task = rig.store.get_task(TASK)
    assert task["stage"] == Stage.DONE and task["status"] == "DONE"
    assert rig.store.latest_candidate(TASK) is None
    assert _no_progress_events(rig) == []
    assert "trying provider-b" not in rig.text()
    proof = json.loads(rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type='task.already_satisfied'").fetchone()["payload"])
    assert proof["provider"] == "provider-a"
    assert proof["gates"][0]["name"] == "docs-already-done" and proof["gates"][0]["status"] == "PASSED"
    assert rig.store.task_remediation_count(TASK, "IMPLEMENT") == 0


def test_no_progress_preserves_redacted_provider_output_for_diagnosis(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"provider-a": "noop-output", "provider-b": "noop-output"})

    assert rig.coordinator.tick() == 1
    assert rig.coordinator.tick() == 0

    events = _no_progress_events(rig)
    assert len(events) == 2
    assert "provider says the requested change is already present" in events[0]["provider_output"]
    assert "no candidate diff produced" in events[0]["provider_output"]
    unsuccessful = json.loads(
        rig.store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type='task.implementation_unsuccessful'"
        ).fetchone()["payload"]
    )
    outputs = [item.get("provider_output", "") for item in unsuccessful["provider_outcomes"]]
    assert any("provider says the requested change is already present" in output for output in outputs)
    persisted = json.dumps({"events": events, "unsuccessful": unsuccessful})
    assert all(
        secret not in persisted
        for secret in ("private-provider-token", "private-bearer-token", "private-prefix")
    )
    assert "***REDACTED***" in persisted
    assert unsuccessful["pool_exhausted"] is True

def test_every_provider_no_progress_is_one_bounded_unresolved_result(tmp_path: Path) -> None:
    from stagemesh.diagnosis import diagnose

    rig = Rig(tmp_path, {"provider-a": "noop", "provider-b": "noop"})

    assert rig.coordinator.tick() == 1  # plan
    assert rig.coordinator.tick() == 0
    assert rig.store.latest_candidate(TASK) is None
    assert rig.stage == Stage.IMPLEMENT
    assert rig.store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
    reason = json.loads(
        rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type='task.implementation_unsuccessful'").fetchone()["payload"]
    )["reason"]
    assert reason.startswith("all_implementation_providers_no_progress")
    assert "provider-a: no_implementation_change" in reason and "provider-b: no_implementation_change" in reason
    diagnosis = diagnose(rig.store, TASK, rig.project)
    assert diagnosis is not None
    assert "--provider" not in diagnosis.recommendation
    assert rig.store.task_remediation_count(TASK, "IMPLEMENT") == 0
    assert not rig.store.conn.execute("SELECT 1 FROM evidence").fetchone()


def test_capacity_then_no_progress_then_success_walks_the_pool(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"provider-a": "weekly-limit", "provider-b": "noop", "provider-c": "ok"},
        pools={IMPLEMENT: ("provider-a", "provider-b", "provider-c"), REVIEW: ("provider-c",)},
    )

    rig.tick(2)

    assert rig.store.latest_candidate(TASK)["produced_by"] == "provider-c"
    text = rig.text()
    assert "fallback: provider-a failed (quota_rate_limit) -> trying provider-b" in text
    assert "fallback: provider-b made no progress (no_implementation_change; task unresolved) -> trying provider-c" in text


def test_no_progress_then_capacity_then_success_walks_the_pool(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"provider-a": "noop", "provider-b": "weekly-limit", "provider-c": "ok"},
        pools={IMPLEMENT: ("provider-a", "provider-b", "provider-c"), REVIEW: ("provider-c",)},
    )

    rig.tick(2)

    assert rig.store.latest_candidate(TASK)["produced_by"] == "provider-c"
    text = rig.text()
    assert "fallback: provider-a made no progress (no_implementation_change; task unresolved) -> trying provider-b" in text
    assert "fallback: provider-b failed (quota_rate_limit) -> trying provider-c" in text


def test_workspace_mutation_is_quarantined_and_next_provider_runs(tmp_path: Path) -> None:
    class MutatingAdapter:
        name = "provider-a"
        command = ("provider-a",)
        capabilities = frozenset({"code", "review", "validate"})

        def check_capacity(self) -> str:
            return CapacityKind.AVAILABLE

        def execute(self, store: Store, task_id: str, claim_id: str | None, project: Path) -> ExecutionResult:
            return ExecutionResult(ExecutionStatus.FAILED, failure_reason="EXTERNAL_WORKSPACE_MUTATION")

    rig = Rig(tmp_path, {"provider-b": "ok"}, pools={IMPLEMENT: ("provider-a", "provider-b"), REVIEW: ("provider-b",)})
    rig.pool.adapters["provider-a"] = MutatingAdapter()

    rig.tick(2)

    candidate = rig.store.latest_candidate(TASK)
    assert candidate["produced_by"] == "provider-b"
    assert rig.stage == Stage.VALIDATE
    assert rig.store.get_task(TASK)["status"] != "BLOCKED"
    text = rig.text()
    assert "quarantined provider-a: task workspace changed outside StageMesh" in text
    assert "fallback: provider-a failed (EXTERNAL_WORKSPACE_MUTATION) -> trying provider-b" in text
    event = json.loads(
        rig.store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type='provider.workspace_quarantined'"
        ).fetchone()["payload"]
    )
    assert event["task_id"] == TASK and event["provider"] == "provider-a"
    assert event["reason"] == "EXTERNAL_WORKSPACE_MUTATION"
    assert event["quarantine_ref"] is None
    integrity = json.loads(
        rig.store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type='provider.workspace_integrity_failure'"
        ).fetchone()["payload"]
    )
    assert integrity["task_id"] == TASK and integrity["provider"] == "provider-a"
    assert integrity["classification"] == "workspace_integrity"
    assert integrity["candidate_produced"] is False
    assert integrity["next_provider"] == "provider-b"
    assert not rig.store.conn.execute(
        "SELECT 1 FROM audit_events WHERE event_type='provider.failure' AND payload LIKE '%EXTERNAL_WORKSPACE_MUTATION%'"
    ).fetchone()


def test_verbose_workspace_mutation_is_quarantined_without_provider_cooldown(tmp_path: Path) -> None:
    class MutatingAdapter:
        name = "provider-a"
        command = ("provider-a",)
        capabilities = frozenset({"code", "review", "validate"})

        def check_capacity(self) -> str:
            return CapacityKind.AVAILABLE

        def execute(self, store: Store, task_id: str, claim_id: str | None, project: Path) -> ExecutionResult:
            return ExecutionResult(
                ExecutionStatus.FAILED,
                capacity_failure=True,
                failure_reason=(
                    "ExternalWorkspaceMutation: EXTERNAL_WORKSPACE_MUTATION: "
                    "mutation=HEAD_REWRITTEN expected_head=abc observed_head=def"
                ),
            )

    rig = Rig(tmp_path, {"provider-b": "ok"}, pools={IMPLEMENT: ("provider-a", "provider-b"), REVIEW: ("provider-b",)})
    rig.pool.adapters["provider-a"] = MutatingAdapter()

    rig.tick(2)

    assert rig.store.latest_candidate(TASK)["produced_by"] == "provider-b"
    assert "fallback: provider-a failed (EXTERNAL_WORKSPACE_MUTATION) -> trying provider-b" in rig.text()
    integrity = json.loads(
        rig.store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type='provider.workspace_integrity_failure'"
        ).fetchone()["payload"]
    )
    assert integrity["provider"] == "provider-a" and integrity["classification"] == "workspace_integrity"
    assert not rig.store.conn.execute(
        "SELECT 1 FROM audit_events WHERE event_type='provider.failure' AND payload LIKE '%EXTERNAL_WORKSPACE_MUTATION%'"
    ).fetchone()


def test_no_progress_does_not_consume_remediation_budget(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"provider-a": "noop", "provider-b": "ok"},
        pools={IMPLEMENT: ("provider-a", "provider-b"), REVIEW: ("provider-b",)},
    )
    before = rig.store.task_remediation_count(TASK, "IMPLEMENT")

    rig.tick(2)

    assert rig.store.latest_candidate(TASK)["produced_by"] == "provider-b"
    assert rig.store.task_remediation_count(TASK, "IMPLEMENT") == before
    assert not rig.store.conn.execute("SELECT 1 FROM audit_events WHERE event_type='task.remediation_queued'").fetchone()
    assert not rig.store.conn.execute("SELECT 1 FROM evidence").fetchone()


def _unsuccessful_reason(rig: Rig) -> str:
    row = rig.store.conn.execute(
        "SELECT event_type, payload FROM audit_events WHERE event_type IN ('task.implementation_unsuccessful', 'task.capacity_failure') ORDER BY created_at, rowid"
    ).fetchall()[-1]
    payload = json.loads(row["payload"])
    assert payload["candidate_produced"] is False
    assert payload["pool_exhausted"] is True
    assert payload["no_further_provider"]
    return str(payload["reason"])


def test_no_progress_then_timeout_exhausts_without_asking_for_a_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stagemesh.diagnosis import diagnose

    monkeypatch.setattr("stagemesh.providers.provider_timeout_seconds", lambda seconds=None: 0.2)
    rig = Rig(
        tmp_path,
        {"provider-a": "noop", "provider-b": "sleep"},
        pools={IMPLEMENT: ("provider-a", "provider-b"), REVIEW: ("provider-b",)},
    )

    assert rig.coordinator.tick() == 1
    assert rig.coordinator.tick() == 0

    reason = _unsuccessful_reason(rig)
    assert reason.startswith("all_implementation_providers_exhausted")
    assert reason.index("provider-a: no_implementation_change") < reason.index("provider-b: provider_timeout")
    payload = json.loads(
        rig.store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type='task.implementation_unsuccessful'"
        ).fetchone()["payload"]
    )
    assert payload["provider_sequence"] == ["provider-a", "provider-b"]
    assert [item["classification"] for item in payload["provider_outcomes"]] == ["no_progress", "timeout"]
    diagnosis = diagnose(rig.store, TASK, rig.project)
    assert diagnosis is not None
    assert "--provider" not in diagnosis.recommendation
    assert "choose another provider" not in diagnosis.recommendation.lower()
    assert rig.store.latest_candidate(TASK) is None
    assert rig.store.task_remediation_count(TASK, "IMPLEMENT") == 0


def test_quota_then_timeout_exhausts_without_operator_provider_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stagemesh.diagnosis import diagnose

    monkeypatch.setattr("stagemesh.providers.provider_timeout_seconds", lambda seconds=None: 0.2)
    rig = Rig(tmp_path, {"provider-a": "weekly-limit", "provider-b": "sleep"})

    assert rig.coordinator.tick() == 1
    assert rig.coordinator.tick() == 0

    reason = _unsuccessful_reason(rig)
    assert "provider-a" in reason and "provider-b: provider_timeout" in reason
    diagnosis = diagnose(rig.store, TASK, rig.project)
    assert "--provider" not in diagnosis.recommendation
    assert "choose another provider" not in diagnosis.recommendation.lower()
    assert rig.store.task_remediation_count(TASK, "IMPLEMENT") == 0


def test_no_progress_then_quota_is_one_bounded_exhausted_result(tmp_path: Path) -> None:
    from stagemesh.diagnosis import diagnose

    rig = Rig(tmp_path, {"provider-a": "noop", "provider-b": "weekly-limit"})

    assert rig.coordinator.tick() == 1
    assert rig.coordinator.tick() == 0
    assert rig.store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
    reason = _unsuccessful_reason(rig)
    assert reason.startswith("all_implementation_providers_exhausted")
    diagnosis = diagnose(rig.store, TASK, rig.project)
    assert "--provider" not in diagnosis.recommendation
    assert rig.store.latest_candidate(TASK) is None


def test_all_capacity_exhaustion_does_not_ask_for_a_provider(tmp_path: Path) -> None:
    from stagemesh.diagnosis import diagnose

    rig = Rig(tmp_path, {"provider-a": "weekly-limit", "provider-b": "weekly-limit"})
    rig.coordinator.tick()
    rig.coordinator.tick()
    reason = _unsuccessful_reason(rig)
    assert reason.startswith("all_implementation_providers_failed")
    diagnosis = diagnose(rig.store, TASK, rig.project)
    assert "--provider" not in diagnosis.recommendation


def test_authentication_exhaustion_is_classified_as_capacity(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"provider-a": "auth-fail", "provider-b": "weekly-limit"})
    rig.coordinator.tick()
    rig.coordinator.tick()
    payload = json.loads(
        rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type='task.capacity_failure'").fetchone()["payload"]
    )
    assert payload["provider_sequence"] == ["provider-a", "provider-b"]
    assert [item["classification"] for item in payload["provider_outcomes"]] == ["capacity", "capacity"]


def test_a_remaining_provider_is_still_attempted(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"provider-a": "noop", "provider-b": "weekly-limit", "provider-c": "ok"},
        pools={IMPLEMENT: ("provider-a", "provider-b", "provider-c"), REVIEW: ("provider-c",)},
    )
    rig.tick(2)
    assert rig.store.latest_candidate(TASK)["produced_by"] == "provider-c"


def test_explicit_provider_pool_does_not_fall_through(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"provider-a": "noop", "provider-b": "ok"},
        pools={IMPLEMENT: ("provider-a",), REVIEW: ("provider-b",)},
    )
    rig.tick(2)
    assert rig.store.latest_candidate(TASK) is None
    assert "trying provider-b" not in rig.text()
    actors = [row["actor"] for row in rig.store.conn.execute("SELECT actor FROM executions")]
    assert actors == ["provider-a"]


def test_no_progress_fallback_does_not_depend_on_provider_names(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"north": "noop", "south": "ok"},
        pools={IMPLEMENT: ("north", "south"), REVIEW: ("south",)},
    )

    rig.tick(2)

    assert rig.store.latest_candidate(TASK)["produced_by"] == "south"
    assert _no_progress_events(rig)[0]["provider"] == "north"
    assert "trying south" in rig.text()


def test_changed_command_makes_a_passing_check_due_for_refresh(tmp_path: Path) -> None:
    from stagemesh.provider_acceptance import _command_requalification_due, provider_command_fingerprint

    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"), capabilities=frozenset({"code"}))
    current = {"status": "PASS", "command_fingerprints": {"code": provider_command_fingerprint(adapter, "code")}}
    assert not _command_requalification_due(current, adapter, tmp_path)
    changed = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass", "--changed"), capabilities=frozenset({"code"}))
    assert _command_requalification_due(current, changed, tmp_path)
    assert not _command_requalification_due({**current, "status": "FAIL"}, changed, tmp_path)

    review_enabled = RuntimeCommandAdapter(
        "synthetic",
        adapter.command,
        capabilities=frozenset({"code", "review"}),
    )
    assert _command_requalification_due(current, review_enabled, tmp_path)


def test_passing_check_bound_to_no_command_is_due_for_requalification(tmp_path: Path) -> None:
    from stagemesh.provider_acceptance import _command_requalification_due

    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"), capabilities=frozenset({"code"}))
    assert _command_requalification_due({"status": "PASS"}, adapter, tmp_path)
    assert _command_requalification_due({"status": "PASS", "command_fingerprints": None}, adapter, tmp_path)
    assert not _command_requalification_due({"status": "FAIL"}, adapter, tmp_path)
