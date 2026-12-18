from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import stagemesh.cli as cli_module
from stagemesh.capacity import CapacityKind
from stagemesh.domain import ExecutionStatus
from stagemesh.git import GitError
from stagemesh.git_identity import GitIdentityError
from stagemesh.persistence import Store
from stagemesh.process_identity import process_identity
from stagemesh.provider_acceptance import (
    DEFAULT_LIVE_ACCEPTANCE_TTL_SECONDS,
    LiveProviderSmokeResult,
    live_provider_readiness,
    provider_command_fingerprint,
    record_live_provider_acceptance,
    refresh_expired_quota_checks,
    run_live_provider_smoke,
    run_provider_acceptance,
)
from stagemesh.provider_cooldown import DEFAULT_FAILURE_COOLDOWN_SECONDS
from stagemesh.provider_pause import set_provider_paused
from stagemesh.providers import RuntimeCommandAdapter
from stagemesh.scheduling import Scheduler


def _read_pid_when_ready(path: Path, timeout: float = 3.0) -> int:
    """Wait for the producer's write, not merely the file-creation boundary."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            value = ""
        if value:
            return int(value)
        time.sleep(0.01)
    raise AssertionError(f"provider did not publish a complete PID to {path}")


def _dispatch_receipt(store, adapter, **changes):
    payload = LiveProviderSmokeResult(
        "PASS", adapter.name, ExecutionStatus.SUCCEEDED, "a" * 40,
        True, True, True, True, True, True, None,
        command_fingerprints={stage: provider_command_fingerprint(adapter, stage) for stage in ("code", "review")},
    ).to_payload()
    payload.update(changes)
    store.add_audit_event("provider.live_acceptance", payload)
    return payload


@pytest.mark.parametrize("defect", ["missing", "stale", "future", "partial", "cross_stage", "command", "cancelled", "unknown", "wrong_provider", "malformed_status", "timed_out"])
def test_dispatch_readiness_requires_current_exact_stage_proof(tmp_path, defect):
    from stagemesh import provider_acceptance as acceptance
    from stagemesh.provider_operations import OperationRefusal

    store = Store(tmp_path / "dispatch.db")
    store.migrate()
    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"))
    changes = {
        "stale": {"checked_at": time.time() - DEFAULT_LIVE_ACCEPTANCE_TTL_SECONDS - 10},
        "future": {"checked_at": time.time() + 100},
        "cross_stage": {"implementation_checked": False},
        "command": {"command_fingerprints": {"code": "a" * 64}},
        "cancelled": {"failure_reason": "provider_smoke_cancelled"},
        "unknown": {"execution_status": "UNKNOWN"},
        "wrong_provider": {"provider": "other"},
        "malformed_status": {"status": []},
        "timed_out": {"timed_out": True},
    }
    try:
        if defect == "partial":
            store.add_audit_event("provider.live_acceptance", {"provider": adapter.name, "implementation_ready": True})
        elif defect != "missing":
            _dispatch_receipt(store, adapter, **changes.get(defect, {}))
        with pytest.raises(OperationRefusal, match="provider_qualification_"):
            acceptance.require_dispatch_readiness(store, adapter.name, "code", adapter=adapter)
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize("raw", ['{"provider":"synthetic","provider":"other"}', '{invalid', '[]'])
def test_dispatch_readiness_does_not_fall_back_past_corrupt_receipt(tmp_path, raw):
    from stagemesh import provider_acceptance as acceptance
    from stagemesh.provider_operations import OperationRefusal

    store = Store(tmp_path / "dispatch.db")
    store.migrate()
    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"))
    try:
        _dispatch_receipt(store, adapter)
        store.conn.execute("INSERT INTO audit_events VALUES (?,?,?,?)",
                           ("bad-receipt", "provider.live_acceptance", raw, time.time() + 1))
        store.conn.commit()
        with pytest.raises(OperationRefusal, match="provider_qualification_invalid"):
            acceptance.require_dispatch_readiness(store, adapter.name, "code", adapter=adapter)
    finally:
        store.close()


def test_dispatch_readiness_accepts_proved_stage_when_other_stage_failed(tmp_path):
    from stagemesh import provider_acceptance as acceptance

    store = Store(tmp_path / "dispatch.db")
    store.migrate()
    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"))
    try:
        _dispatch_receipt(store, adapter, status="FAIL", execution_status="FAILED", review_ready=False,
                          review_json_ok=False, failure_reason="invalid_review_json")
        assert acceptance.require_dispatch_readiness(store, adapter.name, "code", adapter=adapter)["status"] == "PASS"
    finally:
        store.close()


def test_dispatch_qualification_rechecks_receipt_and_binds_reserved_identity(tmp_path):
    from stagemesh import provider_acceptance as acceptance
    from stagemesh import provider_operations as operations
    from stagemesh.review_identity import command_snapshot

    store = Store(tmp_path / "dispatch.db")
    store.migrate()
    store.upsert_task("work", source="github", source_id="1")
    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"))
    inputs = operations.OperationInputs("1", "org/repo", "a" * 40, "b" * 64, "c" * 64,
                                       "IMPLEMENT", None, None, None, None)
    try:
        _dispatch_receipt(store, adapter)
        proof = acceptance.require_dispatch_readiness(store, adapter.name, "code", adapter=adapter)
        intent = operations.reserve_attempt(store, inputs, claim_id=None,
                                             command=command_snapshot(adapter.name, adapter.command))
        _dispatch_receipt(store, adapter, checked_at=0)
        with pytest.raises(operations.OperationRefusal, match="provider_qualification_"):
            acceptance.record_dispatch_qualification(store, intent, adapter=adapter, capability="code")
        assert list(store.task_audit_events("provider.dispatch_qualification", "1")) == []
        _dispatch_receipt(store, adapter)
        receipt = acceptance.record_dispatch_qualification(store, intent, adapter=adapter, capability="code")
        assert receipt["intent_digest"] == intent.intent_digest
        assert receipt["operation_digest"] == inputs.operation_digest
        assert receipt["execution_id"] == intent.execution_id
        assert receipt["inputs"] == dict(operations.asdict(inputs))
        assert receipt["command_fingerprint"] == proof["command_fingerprint"]
        assert receipt["permission"] == receipt["session"] == receipt["usage"] == "NOT_VERIFIED"
        reopened = Store(store.db_path)
        try:
            persisted = json.loads(next(iter(reopened.task_audit_events("provider.dispatch_qualification", "1")))["payload"])
            assert persisted == receipt
        finally:
            reopened.close()
    finally:
        store.close()


def test_dispatch_qualification_cannot_reuse_base_alias_for_changed_effective_command(tmp_path):
    from stagemesh import provider_acceptance as acceptance
    from stagemesh import provider_operations as operations
    from stagemesh.review_identity import command_snapshot

    store = Store(tmp_path / "dispatch.db")
    store.migrate()
    store.upsert_task("work", source="github", source_id="1")
    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"))
    inputs = operations.OperationInputs("1", "org/repo", "a" * 40, "b" * 64, "c" * 64,
                                       "IMPLEMENT", None, None, None, None)
    try:
        _dispatch_receipt(store, adapter)
        intent = operations.reserve_attempt(store, inputs, claim_id=None,
            command=command_snapshot(adapter.name, (*adapter.command, "--different-config"), (adapter.command,)))
        with pytest.raises(operations.OperationRefusal, match="provider_qualification_command_changed"):
            acceptance.record_dispatch_qualification(store, intent, adapter=adapter, capability="code")
        assert list(store.task_audit_events("provider.dispatch_qualification", "1")) == []
    finally:
        store.close()


@pytest.mark.parametrize(
    ("refresh", "retry_expected"),
    [("current", True), ("older", False), ("wrong_command", False), ("review_only", False)],
)
def test_requalification_releases_only_an_older_command_failure(tmp_path, refresh, retry_expected):
    from stagemesh.provider_pool import IMPLEMENT, ProviderPool

    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"))
    pool = ProviderPool([adapter], {IMPLEMENT: (adapter.name,)}, require_live_acceptance=True)
    with contextlib.closing(Store(tmp_path / "dispatch.db")) as store:
        store.migrate()
        if refresh == "older":
            _dispatch_receipt(store, adapter)
        pool.record_failure(store, IMPLEMENT, "1", adapter.name, "provider_qualification_command_changed")
        if refresh == "current":
            _dispatch_receipt(store, adapter)
        elif refresh == "wrong_command":
            other = RuntimeCommandAdapter(adapter.name, (sys.executable, "-c", "print('different')"))
            _dispatch_receipt(store, other)
        elif refresh == "review_only":
            _dispatch_receipt(store, adapter, implementation_checked=False)

        assert pool.evaluate(store, IMPLEMENT, "1")[0].eligible is retry_expected
        pool.record_failure(store, IMPLEMENT, "1", adapter.name, "quota_rate_limit")
        verdict, = pool.evaluate(store, IMPLEMENT, "1")
        assert not verdict.eligible
        deadline = pool.next_retry_at(store, IMPLEMENT, "1")
        assert deadline == verdict.capacity_retry_at
        assert (deadline is not None) is retry_expected
        if retry_expected:
            assert verdict.reason.startswith("provider_cooldown: quota_rate_limit")
            pool.record_failure(store, IMPLEMENT, "1", adapter.name, "provider_qualification_command_changed")
            assert pool.next_retry_at(store, IMPLEMENT, "1") is None


@pytest.mark.parametrize("relative_path", [False, True])
@pytest.mark.parametrize("same_target_aliases", [False, True])
def test_dispatch_readiness_rejects_executable_rebound_by_launch_directory(tmp_path, monkeypatch, relative_path, same_target_aliases):
    import os

    from stagemesh import provider_acceptance as acceptance
    from stagemesh.provider_operations import OperationRefusal

    source, launch = tmp_path / "coordinator", tmp_path / "checkout"
    name = "synthetic.exe" if os.name == "nt" else "synthetic"
    for root in (source, launch):
        (root / "bin").mkdir(parents=True)
        executable = root / "bin" / name
        executable.write_text("synthetic executable identity only")
        executable.chmod(0o755)
    if same_target_aliases:
        original_resolve = Path.resolve
        target = Path(sys.executable).resolve()
        aliases = {source / "bin" / name, launch / "bin" / name}

        def resolve(path, *args, **kwargs):
            return target if path.absolute() in aliases else original_resolve(path, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.chdir(source)
    monkeypatch.setenv("PATH", "bin")
    adapter = RuntimeCommandAdapter("synthetic", ((str(Path("bin") / name) if relative_path else name),))
    store = Store(tmp_path / "dispatch.db")
    store.migrate()
    try:
        _dispatch_receipt(store, adapter)
        with pytest.raises(OperationRefusal, match="provider_qualification_command_changed"):
            acceptance.require_dispatch_readiness(store, adapter.name, "code", adapter=adapter, launch_cwd=launch)
        assert list(store.task_audit_events("provider.dispatch_qualification", "1")) == []
    finally:
        store.close()


def test_dispatch_readiness_absolute_executable_survives_different_launch_directory(tmp_path):
    from stagemesh import provider_acceptance as acceptance

    store = Store(tmp_path / "dispatch.db")
    store.migrate()
    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"))
    try:
        _dispatch_receipt(store, adapter)
        proof = acceptance.require_dispatch_readiness(store, adapter.name, "code", adapter=adapter, launch_cwd=tmp_path)
        assert proof["executable"] == str(Path(sys.executable).resolve())
    finally:
        store.close()


def test_dispatch_readiness_freezes_one_executable_resolution(tmp_path, monkeypatch):
    from stagemesh import provider_acceptance as acceptance

    store = Store(tmp_path / "dispatch.db")
    store.migrate()
    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"))
    try:
        _dispatch_receipt(store, adapter)
        calls = []

        def changing_resolution(token, directory):
            calls.append((token, directory))
            return sys.executable if len(calls) == 1 else str(tmp_path / "unqualified.exe")

        monkeypatch.setattr(acceptance, "_dispatch_executable", changing_resolution)
        proof = acceptance.require_dispatch_readiness(store, adapter.name, "code", adapter=adapter, launch_cwd=tmp_path)
        assert len(calls) == 1
        assert proof["executable"] == str(Path(sys.executable).resolve())
    finally:
        store.close()


def test_dispatch_readiness_preserves_executable_alias_invocation(tmp_path, monkeypatch):
    from stagemesh import provider_acceptance as acceptance

    alias = tmp_path / "environment-python.exe"
    resolved = Path(sys.executable).resolve()
    original_resolve = Path.resolve

    def resolve(path, *args, **kwargs):
        return resolved if path == alias else original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(acceptance, "_dispatch_executable", lambda *_: str(alias))
    monkeypatch.setattr(Path, "resolve", resolve)
    adapter = RuntimeCommandAdapter("synthetic", (str(alias), "-c", "pass"))
    store = Store(tmp_path / "dispatch.db")
    store.migrate()
    try:
        _dispatch_receipt(store, adapter)
        proof = acceptance.require_dispatch_readiness(store, adapter.name, "code", adapter=adapter, launch_cwd=tmp_path)
        assert proof["executable"] == str(resolved)
        assert proof["launch_executable"] == str(alias)
    finally:
        store.close()


@pytest.mark.parametrize("capability", ["code", "review"])
@pytest.mark.parametrize("version", [1, 2])
def test_dispatch_readiness_old_fingerprint_requires_explicit_requalification(tmp_path, capability, version):
    import hashlib

    from stagemesh import provider_acceptance as acceptance
    from stagemesh.provider_operations import OperationRefusal

    store = Store(tmp_path / "dispatch.db")
    store.migrate()
    adapter = RuntimeCommandAdapter("synthetic", (sys.executable, "-c", "pass"))
    old_identity = {"version": version, "capability": capability, "argv": list(adapter.command),
                    "executable": str(Path(sys.executable).resolve())}
    if version == 2:
        old_identity["launch_executable"] = str(Path(sys.executable).absolute())
    old_digest = hashlib.sha256(json.dumps(old_identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    try:
        _dispatch_receipt(store, adapter, command_fingerprints={capability: old_digest})
        before = list(store.conn.iterdump())
        with pytest.raises(OperationRefusal, match="provider_qualification_command_changed"):
            acceptance.require_dispatch_readiness(store, adapter.name, capability, adapter=adapter, launch_cwd=tmp_path)
        assert list(store.conn.iterdump()) == before
    finally:
        store.close()


def test_pid_reader_does_not_treat_file_creation_as_a_completed_write(tmp_path: Path) -> None:
    path = tmp_path / "provider.pid"
    path.touch()

    def publish() -> None:
        time.sleep(0.03)
        path.write_text("12345", encoding="utf-8")

    producer = threading.Thread(target=publish)
    producer.start()
    try:
        assert _read_pid_when_ready(path) == 12345
    finally:
        producer.join()


def test_deterministic_provider_acceptance_record_is_not_project_work(tmp_path: Path) -> None:
    store = Store(tmp_path / "stagemesh.sqlite3")
    store.migrate()

    result = run_provider_acceptance(store, tmp_path)

    task = store.conn.execute(
        "SELECT stage, status, source FROM tasks WHERE source='provider-acceptance'"
    ).fetchone()
    assert result.status == "PASS"
    assert dict(task) == {
        "stage": "DONE",
        "status": "DONE",
        "source": "provider-acceptance",
    }
    store.close()


def test_internal_provider_acceptance_record_is_never_schedulable(tmp_path: Path) -> None:
    store = Store(tmp_path / "stagemesh.sqlite3")
    store.migrate()
    task_id = store.upsert_task(
        "provider acceptance", source="provider-acceptance", source_id="provider-acceptance"
    )

    decision = Scheduler(store).decision(task_id)

    assert decision.eligible is False
    assert decision.reason == "internal provider acceptance record"
    store.close()


def test_deterministic_provider_acceptance_closes_record_after_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stagemesh import provider_acceptance

    store = Store(tmp_path / "stagemesh.sqlite3")
    store.migrate()

    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic provider failed")

    monkeypatch.setattr(provider_acceptance.DryRunProviderAdapter, "execute", fail)

    with pytest.raises(RuntimeError, match="synthetic provider failed"):
        run_provider_acceptance(store, tmp_path)

    task = store.conn.execute(
        "SELECT stage, status FROM tasks WHERE source='provider-acceptance'"
    ).fetchone()
    assert tuple(task) == ("DONE", "DONE")
    store.close()


def test_upgrade_retires_legacy_open_provider_acceptance_record(tmp_path: Path) -> None:
    database = tmp_path / "stagemesh.sqlite3"
    store = Store(database)
    store.migrate()
    task_id = store.upsert_task(
        "provider acceptance", source="provider-acceptance", source_id="provider-acceptance"
    )
    store.conn.execute("DELETE FROM schema_migrations WHERE version>=9")
    store.conn.execute("DELETE FROM migration_audit WHERE version>=9")
    store.conn.commit()
    store.close()

    upgraded = Store(database)
    upgraded.migrate()

    task = upgraded.get_task(task_id)
    assert task["stage"] == "DONE"
    assert task["status"] == "DONE"
    assert upgraded.schema_version() >= 9
    upgraded.close()


def test_missing_tool_host_is_not_treated_as_a_working_provider(tmp_path):
    provider = tmp_path / "broken_provider.py"
    provider.write_text(
        "import sys\n"
        "sys.stdin.read()\n"
        "print('warning: failed to spawn code-mode host: host executable was not found', file=sys.stderr)\n"
        "print('{\"decision\":\"PASS\"}')\n",
        encoding="utf-8",
    )
    adapter = RuntimeCommandAdapter("broken", (sys.executable, str(provider)))
    result = run_live_provider_smoke(adapter, timeout_seconds=20)
    assert result.status == "FAIL"
    assert result.failure_reason == "provider_unavailable"
    assert not result.implementation_ready
    assert not result.review_ready
    assert not result.review_json_ok


def test_missing_tool_host_detection_ignores_ordinary_review_text():
    from stagemesh.providers import _missing_provider_tool_host

    assert not _missing_provider_tool_host("review found a missing executable in the candidate")
    assert not _missing_provider_tool_host("failed to spawn code-mode host: access denied")


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_review_git_history_is_readable_without_source_object_access(tmp_path, monkeypatch, object_format):
    from stagemesh.provider_acceptance import _manual_review_candidate, _prepare_smoke_project
    from stagemesh.providers import _prepare_review_checkout

    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "--quiet", f"--object-format={object_format}"], cwd=source, check=True)
    _prepare_smoke_project(source)
    candidate = _manual_review_candidate(source)
    review = tmp_path / "review"
    run = subprocess.run

    def reject_shell_transport(args, **kwargs):
        assert "fetch" not in args, "local fetch needs an upload-pack child shell"
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", reject_shell_transport)
    assert _prepare_review_checkout(source, review, candidate) is None
    assert not (review / ".git/objects/info/alternates").exists()
    source.rename(tmp_path / "unavailable-source")
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=review, text=True).strip() == candidate
    diff = subprocess.run(["git", "diff", "HEAD^", "HEAD", "--", "provider-smoke.txt"],
                          cwd=review, capture_output=True, text=True, check=True)
    assert "+after" in diff.stdout


def test_review_checkout_refuses_a_timed_out_object_import(tmp_path, monkeypatch):
    from stagemesh.providers import _prepare_review_checkout

    run = subprocess.run

    def interrupt_pack(args, **kwargs):
        if "pack-objects" in args:
            assert kwargs["timeout"] == 2.0
            assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == ""
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        assert "checkout" not in args
        return run(args, **kwargs)

    monkeypatch.setenv("STAGEMESH_PROVIDER_TIMEOUT_SECONDS", "2")
    monkeypatch.setattr(subprocess, "run", interrupt_pack)
    failure = _prepare_review_checkout(tmp_path, tmp_path / "review", "a" * 40)
    assert failure is not None
    assert json.loads(failure) == {"decision": "INFRASTRUCTURE_FAILURE", "reason": "review object import timed out"}


def test_review_checkout_imports_across_filesystems(tmp_path):
    from stagemesh.provider_acceptance import _manual_review_candidate, _prepare_smoke_project
    from stagemesh.providers import _prepare_review_checkout

    other_filesystem = next(
        (path for path in (Path.cwd(), Path("/dev/shm"))
         if path.is_dir() and os.access(path, os.W_OK) and path.stat().st_dev != tmp_path.stat().st_dev),
        None,
    )
    if other_filesystem is None:
        pytest.skip("the test requires two writable filesystems")

    _prepare_smoke_project(tmp_path)
    candidate = _manual_review_candidate(tmp_path)
    with tempfile.TemporaryDirectory(dir=other_filesystem) as review:
        review_path = Path(review)
        assert _prepare_review_checkout(tmp_path, review_path, candidate) is None
        assert (review_path / "provider-smoke.txt").read_text(encoding="utf-8") == "after\n"
        assert not (review_path / ".git/objects/info/alternates").exists()


@pytest.mark.parametrize("defect", ["missing", "corrupt"])
def test_review_checkout_refuses_invalid_history_without_writing_source(tmp_path, defect):
    import zlib

    from stagemesh.provider_acceptance import _manual_review_candidate, _prepare_smoke_project
    from stagemesh.providers import _prepare_review_checkout

    source = tmp_path / "source"
    source.mkdir()
    _prepare_smoke_project(source)
    candidate = _manual_review_candidate(source)
    blob = subprocess.check_output(
        ["git", "rev-parse", "HEAD^:provider-smoke.txt"], cwd=source, text=True,
    ).strip()
    subprocess.run(["git", "config", "remote.origin.url", (tmp_path / "remote").as_uri()], cwd=source, check=True)
    subprocess.run(["git", "config", "remote.origin.promisor", "true"], cwd=source, check=True)
    git_dir = source / ".git"
    object_path = git_dir / "objects" / blob[:2] / blob[2:]
    object_path.chmod(0o600)
    if defect == "missing":
        object_path.unlink()
    else:
        original = zlib.decompress(object_path.read_bytes())
        changed = original.replace(b"before\n", b"broken\n").replace(b"before\r\n", b"broken\r\n")
        assert changed != original
        object_path.write_bytes(zlib.compress(changed))

    def source_state():
        return {path.relative_to(git_dir): path.read_bytes() for path in git_dir.rglob("*") if path.is_file()}

    before = source_state()
    review = tmp_path / "review"
    failure = _prepare_review_checkout(source, review, candidate)
    assert failure is not None
    assert json.loads(failure)["reason"].startswith("review object validation failed")
    assert not (review / "provider-smoke.txt").exists()
    assert source_state() == before


def test_agy_review_patch_is_exact_and_fails_closed_when_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stagemesh import providers
    from stagemesh.provider_acceptance import _manual_review_candidate, _prepare_smoke_project
    from stagemesh.providers import _agy_review_patch, _prepare_review_checkout

    source = tmp_path / "source"
    source.mkdir()
    _prepare_smoke_project(source)
    candidate = _manual_review_candidate(source)
    review = tmp_path / "review"
    assert _prepare_review_checkout(source, review, candidate) is None

    patch, error = _agy_review_patch(review, candidate)

    assert error is None
    assert "provider-smoke.txt" in patch
    assert "-before" in patch and "+after" in patch

    monkeypatch.setattr(providers, "MAX_AGY_REVIEW_PATCH_CHARS", 10)
    patch, error = _agy_review_patch(review, candidate)
    assert patch == ""
    assert error is not None and "exceeds the bounded prompt limit" in error


@pytest.mark.parametrize("oversized", [False, True])
def test_codex_review_receives_complete_bound_diff_without_shell_access(tmp_path, monkeypatch, oversized):
    import hashlib

    from stagemesh import providers
    from stagemesh.contracts import CONTRACT_VERSION, ChangeContract, canonical_contract_json
    from stagemesh.git import GitWorkspace

    project = tmp_path / "repo"
    git = GitWorkspace(project)
    git.init_if_needed()
    git.run("config", "user.email", "test@example.invalid")
    git.run("config", "user.name", "StageMesh Test")
    readme = project / "README.md"
    source = project / "classification.py"
    initial = "def classify():\n    # Surrounding classification rule\n" + "    # Supporting context\n" * 12
    readme.write_text("base\n", encoding="utf-8")
    source.write_text(initial + "    return 'old'\n", encoding="utf-8")
    baseline = git.commit_all("test baseline")
    readme.write_text("first change\n", encoding="utf-8")
    git.commit_all("first change")
    source.write_text(initial + "    return 'new'\n", encoding="utf-8")
    candidate = git.commit_all("second change")
    with contextlib.closing(Store(tmp_path / "review.sqlite3")) as store:
        store.migrate()
        task = store.upsert_task("Check classification")
        store.add_candidate(task, candidate, "codex", durable_handoff=True)
        contract = ChangeContract(objective="Check classification", allowed_files=("README.md", "classification.py"))
        canonical = canonical_contract_json(contract)
        store.bind_contract(task, candidate, baseline, CONTRACT_VERSION, hashlib.sha256(canonical.encode()).hexdigest(), canonical)
        fake_codex = tmp_path / "codex_review.py"
        fake_codex.write_text(
            "import json, sys\n"
            "lines = sys.stdin.read().splitlines()\n"
            "patch = next((json.loads(line) for line in lines if line.startswith('{\"baseline_sha\":')), None)\n"
            "if patch is None:\n"
            "    print(json.dumps({'decision': 'REVIEW_INCOMPLETE', 'reason': 'Shell access unavailable'}))\n"
            "    sys.exit(0)\n"
            "assert patch['baseline_sha'] == sys.argv[1] and patch['candidate_sha'] == sys.argv[2]\n"
            "assert '-base' in patch['diff'].splitlines() and '+first change' in patch['diff'].splitlines()\n"
            "assert \"+    return 'new'\" in patch['diff'].splitlines()\n"
            "assert 'Surrounding classification rule' in patch['diff']\n"
            "assert '<bundled-skill id=\"verification-before-completion\">' in lines\n"
            "assert 'NO COMPLETION CLAIMS WITHOUT FRESH VERIFICATION EVIDENCE' in lines\n"
            "print(json.dumps({'decision': 'PASS'}))\n",
            encoding="utf-8",
        )
        # The fixture launches Python instead of a real signed-in Codex CLI.
        monkeypatch.setattr(providers, "_authorization_refusal", lambda *_args, **_kwargs: None)
        if oversized:
            monkeypatch.setattr(providers, "MAX_CODEX_REVIEW_PATCH_BYTES", 10)
        adapter = RuntimeCommandAdapter("codex", (sys.executable, str(fake_codex), baseline, candidate))

        response = adapter.review_candidate("Review the exact candidate.", project, candidate, store=store, task_id=task)

        assert json.loads(response)["decision"] == ("REVIEW_INCOMPLETE" if oversized else "PASS"), response


@pytest.mark.parametrize("probe_mode", ["unread", "stripped", "raw"])
def test_codex_review_smoke_requires_checkout_read(tmp_path, monkeypatch, probe_mode):
    from stagemesh import providers

    reviewer = tmp_path / "reviewer.py"
    reviewer.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "prompt = sys.stdin.read()\n"
        "verdict = {'decision': 'PASS'}\n"
        "if sys.argv[1] != 'unread':\n"
        "    assert 'provider-smoke-review.txt' in prompt\n"
        "    raw = Path('provider-smoke-review.txt').read_text(encoding='utf-8')\n"
        "    marker = raw.strip()\n"
        "    assert marker and marker not in prompt\n"
        "    verdict['review_probe'] = marker if sys.argv[1] == 'stripped' else raw\n"
        "print(json.dumps(verdict))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(providers, "_authorization_refusal", lambda *_args, **_kwargs: None)
    adapter = RuntimeCommandAdapter("codex", (sys.executable, str(reviewer), probe_mode), frozenset({"review"}))

    result = run_live_provider_smoke(adapter)
    reads_checkout = probe_mode != "unread"

    assert result.review_json_ok is True
    assert result.review_ready is reads_checkout
    assert result.status == ("PASS" if reads_checkout else "FAIL")
    assert result.failure_reason == (None if reads_checkout else "review_workspace_read_unverified")


def test_provider_smoke_runs_selected_provider_in_temporary_fixture(tmp_path: Path) -> None:
    project = tmp_path / "project"
    runtime = project / ".stagemesh"
    runtime.mkdir(parents=True)
    provider = tmp_path / "provider.py"
    provider.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "sys.stdin.read()\n"
        "Path('provider-smoke.txt').write_text('after\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    command = shlex.join([sys.executable, str(provider)])
    (runtime / "config.json").write_text(
        json.dumps({"providers": {"smoke": {"command": command, "capabilities": ["IMPLEMENT"]}}}),
        encoding="utf-8",
    )
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "provider-smoke", "--provider", "smoke", "--json"])

    data = json.loads(out.getvalue())
    assert code == 0
    assert data["status"] == "PASS"
    assert data["provider"] == "smoke"
    assert data["execution_status"] == "SUCCEEDED"
    assert data["file_ok"] is True


@pytest.mark.parametrize(("review_capacity", "reason"), [
    (CapacityKind.UNKNOWN, "provider_unavailable"),
    (CapacityKind.PERMISSION, "provider_permission_denied"),
])
def test_smoke_does_not_start_implementation_when_review_command_cannot_run(tmp_path, review_capacity, reason):
    from dataclasses import replace

    marker = tmp_path / "implementation-started"
    implementation = tmp_path / "implementation.py"
    implementation.write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).touch()\n"
        "Path('provider-smoke.txt').write_text('after\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    unavailable = tmp_path / "agy.exe"
    if review_capacity == CapacityKind.PERMISSION:
        unavailable.touch()
        unavailable.chmod(0o700)
    adapter = RuntimeCommandAdapter(
        "smoke", (sys.executable, str(implementation)), review_command=(str(unavailable),),
    )
    assert adapter.check_capacity() == CapacityKind.AVAILABLE
    assert adapter.check_stage_capacity("review") == review_capacity

    result = run_live_provider_smoke(adapter)

    assert not marker.exists()
    assert result.status == "FAIL" and result.failure_reason == reason
    assert not result.implementation_checked and not result.review_checked
    assert not result.implementation_ready and not result.review_ready

    review = (sys.executable, "-c", "print('{\"decision\":\"PASS\"}')")
    recovered = run_live_provider_smoke(replace(adapter, review_command=review))
    assert recovered.status == "PASS" and marker.exists()
    assert recovered.implementation_ready and recovered.review_ready


def test_review_only_smoke_uses_the_review_command_override(tmp_path):
    adapter = RuntimeCommandAdapter(
        "smoke", (str(tmp_path / "missing-provider"),), frozenset({"review"}),
        review_command=(sys.executable, "-c", "print('{\"decision\":\"PASS\"}')"),
    )

    result = run_live_provider_smoke(adapter)

    assert result.status == "PASS"
    assert not result.implementation_checked
    assert result.review_checked and result.review_ready


def test_provider_acceptance_live_runs_selected_provider(tmp_path: Path) -> None:
    project = tmp_path / "project"
    runtime = project / ".stagemesh"
    runtime.mkdir(parents=True)
    provider = tmp_path / "provider.py"
    provider.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "sys.stdin.read()\n"
        "Path('provider-smoke.txt').write_text('after\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    command = shlex.join([sys.executable, str(provider)])
    (runtime / "config.json").write_text(
        json.dumps({"providers": {"smoke": {"command": command, "capabilities": ["IMPLEMENT"]}}}),
        encoding="utf-8",
    )
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "provider-acceptance", "--live", "--provider", "smoke", "--json"])

    data = json.loads(out.getvalue())
    assert code == 0
    assert data["status"] == "PASS"
    assert data["provider"] == "smoke"
    assert data["file_ok"] is True
    assert data["implementation_checked"] is True
    assert data["review_checked"] is False
    assert data["implementation_ready"] is True
    assert data["review_ready"] is True


def test_provider_acceptance_live_proves_review_json_for_review_provider(tmp_path: Path) -> None:
    project = tmp_path / "project"
    runtime = project / ".stagemesh"
    runtime.mkdir(parents=True)
    provider = tmp_path / "reviewer.py"
    provider.write_text(
        "import sys\n"
        "sys.stdin.read()\n"
        "print('{\"decision\":\"PASS\"}')\n",
        encoding="utf-8",
    )
    command = shlex.join([sys.executable, str(provider)])
    (runtime / "config.json").write_text(
        json.dumps({"providers": {"reviewer": {"command": command, "capabilities": ["REVIEW"]}}}),
        encoding="utf-8",
    )
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "provider-acceptance", "--live", "--provider", "reviewer", "--json"])

    data = json.loads(out.getvalue())
    assert code == 0
    assert data["status"] == "PASS"
    assert data["implementation_checked"] is False
    assert data["review_checked"] is True
    assert data["implementation_ready"] is True
    assert data["review_ready"] is True
    assert data["review_json_ok"] is True


def test_provider_acceptance_live_classifies_timeout_failure_and_kills_process(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    runtime = project / ".stagemesh"
    runtime.mkdir(parents=True)
    pid_file = tmp_path / "slow.pid"
    provider = tmp_path / "provider.py"
    provider.write_text(
        "import os\n"
        "import sys\n"
        "import time\n"
        "from pathlib import Path\n"
        f"Path(r'{pid_file}').write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    command = shlex.join([sys.executable, str(provider)])
    (runtime / "config.json").write_text(
        json.dumps({"providers": {"slow": {"command": command, "capabilities": ["IMPLEMENT"]}}}),
        encoding="utf-8",
    )
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(
            ["--project", str(project), "provider-acceptance", "--live", "--provider", "slow", "--timeout", "0.2", "--json"]
        )

    data = json.loads(out.getvalue())
    assert code == 1
    assert data["status"] == "FAIL"
    assert data["timed_out"] is True
    assert data["implementation_checked"] is True
    assert data["implementation_ready"] is False
    assert data["failure_reason"] == "provider_timeout"

    pid = _read_pid_when_ready(pid_file)
    deadline = time.time() + 3.0
    killed = False
    while time.time() < deadline:
        if process_identity(pid) is None:
            killed = True
            break
        time.sleep(0.05)
    assert killed is True


def test_provider_acceptance_live_classifies_review_timeout_failure_and_kills_process(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    runtime = project / ".stagemesh"
    runtime.mkdir(parents=True)
    pid_file = tmp_path / "reviewer.pid"
    provider = tmp_path / "reviewer.py"
    provider.write_text(
        "import os\n"
        "import sys\n"
        "import time\n"
        "from pathlib import Path\n"
        f"Path(r'{pid_file}').write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    command = shlex.join([sys.executable, str(provider)])
    (runtime / "config.json").write_text(
        json.dumps({"providers": {"slow_review": {"command": command, "capabilities": ["REVIEW"]}}}),
        encoding="utf-8",
    )
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(
            ["--project", str(project), "provider-acceptance", "--live", "--provider", "slow_review", "--timeout", "0.2", "--json"]
        )

    data = json.loads(out.getvalue())
    assert code == 1
    assert data["status"] == "FAIL"
    assert data["timed_out"] is True
    assert data["review_checked"] is True
    assert data["review_ready"] is False
    assert data["failure_reason"] == "provider_timeout"

    pid = _read_pid_when_ready(pid_file)
    deadline = time.time() + 3.0
    killed = False
    while time.time() < deadline:
        if process_identity(pid) is None:
            killed = True
            break
        time.sleep(0.05)
    assert killed is True


def test_run_live_provider_smoke_enforces_timeout_and_kills_hanging_process(tmp_path: Path) -> None:
    pid_file = tmp_path / "direct.pid"
    script = tmp_path / "hanging.py"
    script.write_text(
        "import os\n"
        "import sys\n"
        "import time\n"
        "from pathlib import Path\n"
        f"Path(r'{pid_file}').write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    adapter = RuntimeCommandAdapter(
        name="hanging",
        command=(sys.executable, str(script)),
        capabilities=frozenset({"code"}),
    )

    result = run_live_provider_smoke(adapter, timeout_seconds=0.2)
    assert result.status == "FAIL"
    assert result.timed_out is True
    assert result.failure_reason == "provider_timeout"
    assert result.implementation_ready is False

    pid = _read_pid_when_ready(pid_file)
    deadline = time.time() + 3.0
    killed = False
    while time.time() < deadline:
        if process_identity(pid) is None:
            killed = True
            break
        time.sleep(0.05)
    assert killed is True


def test_run_live_provider_smoke_classifies_adapter_timeout_exception() -> None:
    class TimeoutAdapter:
        name = "timeout"
        capabilities = frozenset({"code"})

        def check_capacity(self) -> str:
            return CapacityKind.AVAILABLE

        def execute(self, store: Store, task_id: str, claim_id: str | None, project: Path):
            raise subprocess.TimeoutExpired(["timeout"], timeout=1)

    result = run_live_provider_smoke(TimeoutAdapter(), timeout_seconds=1)

    assert result.status == "FAIL"
    assert result.timed_out is True
    assert result.failure_reason == "provider_timeout"
    assert result.implementation_ready is False


def test_run_live_provider_smoke_reports_git_permission_failure_without_traceback() -> None:
    class GitFailingAdapter:
        name = "git-failing"
        capabilities = frozenset({"code"})

        def check_capacity(self) -> str:
            return CapacityKind.AVAILABLE

        def execute(self, store: Store, task_id: str, claim_id: str | None, project: Path):
            raise GitError("error: open(\"provider-smoke.txt\"): Permission denied\nfatal: updating files failed")

    result = run_live_provider_smoke(GitFailingAdapter(), timeout_seconds=1)

    assert result.status == "FAIL"
    assert result.execution_status == ExecutionStatus.FAILED
    assert result.failure_reason == "provider_smoke_git_permission_denied"
    assert result.implementation_checked is True
    assert result.implementation_ready is False
    assert result.review_ready is True


def test_capacity_reports_command_availability_separately_from_live_readiness(tmp_path: Path) -> None:
    project = tmp_path / "project"
    runtime = project / ".stagemesh"
    runtime.mkdir(parents=True)
    provider = tmp_path / "provider.py"
    provider.write_text("print('{\"decision\":\"PASS\"}')\n", encoding="utf-8")
    command = shlex.join([sys.executable, str(provider)])
    (runtime / "config.json").write_text(
        json.dumps({"providers": {"smoke": {"command": command, "capabilities": ["REVIEW"]}}}),
        encoding="utf-8",
    )
    out = io.StringIO()

    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "capacity", "--json"])

    data = json.loads(out.getvalue())
    smoke = next(row for row in data["providers"] if row["provider"] == "smoke")
    assert code == 0
    assert smoke["command_available"] is True
    assert smoke["live_acceptance"] == "not_run"  # backward compatible string; per-capability readiness is separate
    assert smoke["live_readiness"]["REVIEW"]["ready"] is False
    assert "live_acceptance_unproven" in smoke["live_readiness"]["REVIEW"]["reason"]
    assert smoke["live_readiness"]["IMPLEMENT"] == "not_applicable"
    assert _review_verdict(data)["eligible"] is True  # never live-checked is still usable unless live acceptance is required


def _capacity_json(project: Path, *extra: str) -> dict:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(project), "capacity", "--json", *extra])
    assert code == 0
    return json.loads(out.getvalue())


def _smoke_project(tmp_path: Path, *, missing_command: bool = False) -> Path:
    project = tmp_path / "project"
    runtime = project / ".stagemesh"
    runtime.mkdir(parents=True)
    provider = tmp_path / "provider.py"
    provider.write_text("print('{\"decision\":\"PASS\"}')" + chr(10), encoding="utf-8")
    command = "stagemesh-no-such-cli-xyz" if missing_command else shlex.join([sys.executable, str(provider)])
    (runtime / "config.json").write_text(
        json.dumps({"providers": {"smoke": {"command": command, "capabilities": ["REVIEW"]}}}),
        encoding="utf-8",
    )
    return project


def _review_verdict(data: dict, provider: str = "smoke") -> dict:
    return next(v for v in data["stages"]["REVIEW"]["verdicts"] if v["provider"] == provider)


def test_capacity_does_not_require_live_acceptance_by_default_but_can_show_the_required_view(tmp_path: Path) -> None:
    project = _smoke_project(tmp_path)

    default = _capacity_json(project)
    strict = _capacity_json(project, "--require-live-acceptance")

    default_row = next(r for r in default["providers"] if r["provider"] == "smoke")
    strict_row = next(r for r in strict["providers"] if r["provider"] == "smoke")
    assert default_row["live_acceptance"] == strict_row["live_acceptance"] == "not_run"
    assert default_row["live_readiness"] == strict_row["live_readiness"]  # readiness is reported either way
    assert "live_acceptance" not in _review_verdict(default)["reason"]  # eligible: never blocked for lack of a live check
    assert _review_verdict(default)["eligible"] is True
    required = _review_verdict(strict)
    assert required["eligible"] is False and required["reason"].startswith("live_acceptance_unproven")
    assert "provider-acceptance --live --provider smoke" in required["reason"]  # tells the operator what to run


def test_capacity_names_an_unavailable_provider_differently_from_one_that_needs_live_acceptance(tmp_path: Path) -> None:
    missing = _review_verdict(_capacity_json(_smoke_project(tmp_path / "a", missing_command=True), "--require-live-acceptance"))
    unproven = _review_verdict(_capacity_json(_smoke_project(tmp_path / "b"), "--require-live-acceptance"))

    assert missing["eligible"] is False and not missing["reason"].startswith("live_acceptance")  # unavailable: the command is the problem
    assert unproven["eligible"] is False and unproven["reason"].startswith("live_acceptance_unproven")  # available: it just was not proven


def test_live_acceptance_mode_queue_default_skips_failed_only_and_required_flag_is_opt_in() -> None:
    queue_default = argparse.Namespace()
    required = argparse.Namespace(require_live_acceptance=True)

    assert cli_module._live_acceptance_mode(queue_default, queue=True) == cli_module.LIVE_ACCEPTANCE_SKIP_FAILED
    assert cli_module._live_acceptance_mode(queue_default, queue=False) is None  # single-task continue ignores live acceptance
    assert cli_module._live_acceptance_mode(required, queue=True) == cli_module.LIVE_ACCEPTANCE_REQUIRED
    parser = cli_module.build_parser()
    assert parser.parse_args(["queue-run", "--concurrency", "1"]).require_live_acceptance is False
    assert parser.parse_args(["queue-run", "--concurrency", "1", "--require-live-acceptance"]).require_live_acceptance is True


@pytest.mark.parametrize("mode,required,block_unproven", [(None, False, False), ("skip_failed", True, False), ("required", True, True)])
def test_child_coordinator_applies_live_acceptance_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                        mode: str | None, required: bool, block_unproven: bool) -> None:
    project = _smoke_project(tmp_path)
    argv = ["--project", str(project), "continue", "--task", "generic-task"]
    if mode is not None:
        argv += ["--live-acceptance", mode]
    args = cli_module.build_parser().parse_args(argv)
    seen = {}

    class PoolReached(Exception):
        pass

    def pool(*args, **kwargs):
        seen.update(kwargs)
        raise PoolReached

    monkeypatch.setattr(cli_module, "ProviderPool", pool)
    store = Store(tmp_path / "child.sqlite3")
    store.migrate()
    try:
        with pytest.raises(PoolReached):
            cli_module._build_coordinator(args, project, cli_module.load_config(project), store, None)
    finally:
        store.close()
    assert seen["require_live_acceptance"] is required
    assert seen["block_unproven"] is block_unproven


def test_live_provider_readiness_is_capability_specific_for_mixed_results(tmp_path: Path) -> None:
    store = Store(tmp_path / "stagemesh.sqlite3")
    store.migrate()
    try:
        record_live_provider_acceptance(
            store,
            LiveProviderSmokeResult(
                "FAIL",
                "mixed",
                ExecutionStatus.FAILED,
                "candidate-sha",
                True,
                True,
                True,
                True,
                False,
                False,
                "invalid_review_json",
            ),
        )

        implementation_ready, implementation_reason = live_provider_readiness(store, "mixed", "code")
        review_ready, review_reason = live_provider_readiness(store, "mixed", "review")
    finally:
        store.close()

    assert implementation_ready is True
    assert implementation_reason == "live_acceptance_passed"
    assert review_ready is False
    assert review_reason == "live_acceptance_failed: invalid_review_json"


def test_implementation_only_failure_does_not_poison_unchecked_review_capability(tmp_path: Path) -> None:
    store = Store(tmp_path / "stagemesh.sqlite3")
    store.migrate()
    try:
        record_live_provider_acceptance(
            store,
            LiveProviderSmokeResult(
                "FAIL",
                "grok",
                ExecutionStatus.FAILED,
                None,
                False,
                True,
                False,
                False,
                True,
                False,
                "no_implementation_change",
            ),
        )

        implementation_ready, implementation_reason = live_provider_readiness(store, "grok", "code")
        review_ready, review_reason = live_provider_readiness(store, "grok", "review")
    finally:
        store.close()

    assert implementation_ready is False
    assert implementation_reason == "live_acceptance_failed: no_implementation_change"
    assert review_ready is False
    assert review_reason.startswith("live_acceptance_unproven: the latest check did not exercise review")


def test_live_provider_readiness_treats_old_passing_acceptance_as_stale(tmp_path: Path) -> None:
    store = Store(tmp_path / "stagemesh.sqlite3")
    store.migrate()
    try:
        payload = LiveProviderSmokeResult(
            "PASS",
            "smoke",
            ExecutionStatus.SUCCEEDED,
            "candidate-sha",
            True,
            False,
            True,
            True,
            True,
            True,
            None,
        ).to_payload()
        payload["checked_at"] = time.time() - DEFAULT_LIVE_ACCEPTANCE_TTL_SECONDS - 1
        store.add_audit_event("provider.live_acceptance", payload)

        ready, reason = live_provider_readiness(store, "smoke", "review")
    finally:
        store.close()

    assert ready is False
    assert reason.startswith("live_acceptance_stale")
    assert "provider-acceptance --live --provider smoke" in reason


@pytest.mark.parametrize("invalid_time", [True, 0, -1, "invalid", 10**400, 4_102_444_800])
def test_live_provider_receipt_requires_valid_check_time(tmp_path: Path, invalid_time) -> None:
    store = Store(tmp_path / "stagemesh.sqlite3")
    store.migrate()
    try:
        payload = LiveProviderSmokeResult(
            "PASS", "smoke", ExecutionStatus.SUCCEEDED, "candidate-sha",
            True, True, True, True, True, True, None,
        ).to_payload()
        payload["checked_at"] = invalid_time
        store.add_audit_event("provider.live_acceptance", payload)
        assert live_provider_readiness(store, "smoke", "code")[0] is False
    finally:
        store.close()


@pytest.mark.parametrize(
    ("checked_at", "expected_state"),
    [
        pytest.param(10**400, "failed", id="overflow"),
        pytest.param("invalid", "failed", id="malformed"),
        pytest.param(True, "failed", id="boolean"),
        pytest.param(4_102_444_800, "failed", id="future"),
        pytest.param(1, "retry_due", id="expired"),
    ],
)
def test_capacity_fails_closed_on_invalid_quota_receipt_time(tmp_path: Path, checked_at, expected_state) -> None:
    project = _smoke_project(tmp_path)
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    try:
        payload = LiveProviderSmokeResult(
            "FAIL", "smoke", ExecutionStatus.FAILED, None,
            False, False, True, False, False, False, "quota_rate_limit",
        ).to_payload()
        payload["checked_at"] = checked_at
        store.add_audit_event("provider.live_acceptance", payload)
    finally:
        store.close()

    data = _capacity_json(project, "--require-live-acceptance")

    verdict = _review_verdict(data)
    provider = next(row for row in data["providers"] if row["provider"] == "smoke")
    assert verdict["eligible"] is False
    assert verdict["reason"].startswith(f"live_acceptance_{expected_state}:")
    assert provider["live_status"]["state"] == expected_state
    assert provider["live_status"]["checked_at"] == (checked_at if expected_state == "retry_due" else None)


@pytest.mark.parametrize(
    "retry_at",
    [pytest.param(10**400, id="overflow"), pytest.param(True, id="boolean"), "invalid", float("inf"), None],
)
def test_quota_refresh_uses_timeout_backoff_when_retry_deadline_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retry_at: object,
) -> None:
    store = Store(tmp_path / "stagemesh.sqlite3")
    store.migrate()
    adapter = RuntimeCommandAdapter("smoke", (sys.executable,), frozenset({"code"}))
    probes = []

    def smoke(adapter, **_kwargs):
        probes.append(adapter.name)
        return LiveProviderSmokeResult(
            "PASS", adapter.name, ExecutionStatus.SUCCEEDED, None,
            True, True, False, True, True, True, None,
        )

    monkeypatch.setattr("stagemesh.provider_acceptance.run_live_provider_smoke", smoke)
    try:
        failed = LiveProviderSmokeResult(
            "FAIL", adapter.name, ExecutionStatus.FAILED, None,
            False, True, False, False, True, True, "quota_rate_limit",
        ).to_payload()
        failed["checked_at"] = 1
        store.add_audit_event("provider.live_acceptance", failed)
        timeout_id = store.add_audit_event("provider.failure", {
            "provider": adapter.name, "reason": "provider_timeout", "stage": "IMPLEMENT", "retry_at": retry_at,
        })
        created_at = store.conn.execute("SELECT created_at FROM audit_events WHERE id=?", (timeout_id,)).fetchone()[0]
        deadline = created_at + DEFAULT_FAILURE_COOLDOWN_SECONDS
        now = deadline - 1
        monkeypatch.setattr("stagemesh.provider_acceptance.time", SimpleNamespace(time=lambda: now))

        changes = store.conn.total_changes
        refresh_expired_quota_checks(store, tmp_path, [adapter])
        assert probes == [] and store.conn.total_changes == changes

        now = deadline
        refresh_expired_quota_checks(store, tmp_path, [adapter])
        assert probes == [adapter.name]
    finally:
        store.close()


@pytest.mark.parametrize("unavailable", ["paused", "denied", "missing_executable", "missing_review_executable"])
def test_quota_refresh_waits_for_a_callable_authorized_unpaused_cli(tmp_path, monkeypatch, unavailable):
    database = tmp_path / "stagemesh.sqlite3"
    primary = RuntimeCommandAdapter("primary", (sys.executable,), frozenset({"code", "review"}))
    alternative = RuntimeCommandAdapter("alternative", (sys.executable,), frozenset({"code"}))
    blocked_primary = RuntimeCommandAdapter(
        primary.name,
        (str(tmp_path / "missing-provider"),) if unavailable == "missing_executable" else primary.command,
        primary.capabilities,
        review_command=(str(tmp_path / "missing-reviewer"),) if unavailable == "missing_review_executable" else None,
        denied="not permitted" if unavailable == "denied" else None,
    )
    probes = []

    def smoke(adapter, **_kwargs):
        probes.append(adapter.name)
        return LiveProviderSmokeResult(
            "PASS", adapter.name, ExecutionStatus.SUCCEEDED, None,
            True, True, False, True, True, True, None,
        )

    monkeypatch.setattr("stagemesh.provider_acceptance.run_live_provider_smoke", smoke)
    with contextlib.closing(Store(database)) as store:
        store.migrate()
        for adapter in (primary, alternative):
            failed = LiveProviderSmokeResult(
                "FAIL", adapter.name, ExecutionStatus.FAILED, None,
                False, True, False, False, True, True, "quota_rate_limit",
            ).to_payload()
            failed["checked_at"] = 1
            store.add_audit_event("provider.live_acceptance", failed)
        if unavailable == "paused":
            set_provider_paused(store, primary.name, [primary.name], paused=True)

    with contextlib.closing(Store(database)) as store:
        refresh_expired_quota_checks(store, tmp_path, [blocked_primary, alternative])
        assert probes == [alternative.name]
        receipts = store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type='provider.live_acceptance' ORDER BY rowid"
        ).fetchall()
        primary_receipt, = [payload for row in receipts if (payload := json.loads(row["payload"]))["provider"] == primary.name]
        assert primary_receipt["failure_reason"] == "quota_rate_limit"

        if unavailable == "paused":
            set_provider_paused(store, primary.name, [primary.name], paused=False)
        refresh_expired_quota_checks(store, tmp_path, [primary, alternative])
        assert probes == [alternative.name, primary.name]


@pytest.mark.parametrize(("pause_during", "primary_launches"), [
    ("checkout_setup", ()),
    ("implementation", ("code",)),
    ("manual_review_candidate", ()),
    ("review", ("review",)),
])
def test_auto_smoke_honors_pause_committed_during_probe(tmp_path, monkeypatch, pause_during, primary_launches):
    from stagemesh import provider_acceptance
    from stagemesh.execution import ExecutionResult

    database = tmp_path / "stagemesh.sqlite3"
    capabilities = frozenset({"review"} if pause_during in {"manual_review_candidate", "review"} else {"code", "review"})
    primary = RuntimeCommandAdapter("primary", (sys.executable,), capabilities)
    alternative = RuntimeCommandAdapter("alternative", (sys.executable,), frozenset({"review"}))
    launches = []
    paused = False

    def pause_primary():
        nonlocal paused
        if not paused:
            with contextlib.closing(Store(database)) as operator:
                set_provider_paused(operator, primary.name, [primary.name], paused=True)
            paused = True

    prepare_project = provider_acceptance._prepare_smoke_project
    prepare_review = provider_acceptance._manual_review_candidate

    def prepare_checkout(project):
        prepare_project(project)
        if pause_during == "checkout_setup":
            pause_primary()

    def prepare_candidate(project):
        candidate = prepare_review(project)
        if pause_during == "manual_review_candidate":
            pause_primary()
        return candidate

    def implement(adapter, *_args):
        launches.append((adapter.name, "code"))
        if pause_during == "implementation":
            pause_primary()
        return ExecutionResult(ExecutionStatus.SUCCEEDED)

    def review(adapter, *_args):
        launches.append((adapter.name, "review"))
        if pause_during == "review" and adapter.name == primary.name:
            pause_primary()
        return '{"decision":"PASS"}'

    monkeypatch.setattr(provider_acceptance, "_prepare_smoke_project", prepare_checkout)
    monkeypatch.setattr(provider_acceptance, "_manual_review_candidate", prepare_candidate)
    monkeypatch.setattr(RuntimeCommandAdapter, "execute", implement)
    monkeypatch.setattr(RuntimeCommandAdapter, "review_candidate", review)

    with contextlib.closing(Store(database)) as store:
        store.migrate()
        for adapter in (primary, alternative):
            failed = LiveProviderSmokeResult(
                "FAIL", adapter.name, ExecutionStatus.FAILED, None,
                False, "code" in adapter.capabilities, True, False, False, False, "quota_rate_limit",
            ).to_payload()
            failed["checked_at"] = 1
            store.add_audit_event("provider.live_acceptance", failed)

        refresh_expired_quota_checks(store, tmp_path, [primary, alternative])

        expected = [(primary.name, capability) for capability in primary_launches]
        assert paused and launches == [*expected, (alternative.name, "review")]
        receipts = [json.loads(row["payload"]) for row in store.conn.execute(
            "SELECT payload FROM audit_events WHERE event_type='provider.live_acceptance' ORDER BY rowid"
        )]
        primary_receipt, = [payload for payload in receipts if payload["provider"] == primary.name]
        assert primary_receipt["failure_reason"] == "quota_rate_limit" and primary_receipt["checked_at"] == 1
        assert receipts[-1]["provider"] == alternative.name and receipts[-1]["status"] == "PASS"


def test_capacity_strict_mode_fails_closed_on_stale_live_acceptance(tmp_path: Path) -> None:
    project = _smoke_project(tmp_path)
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    store.migrate()
    try:
        payload = LiveProviderSmokeResult(
            "PASS",
            "smoke",
            ExecutionStatus.SUCCEEDED,
            "candidate-sha",
            True,
            False,
            True,
            True,
            True,
            True,
            None,
        ).to_payload()
        adapter = RuntimeCommandAdapter("smoke", (sys.executable, str(tmp_path / "provider.py")), frozenset({"review"}))
        payload["command_fingerprints"] = {"review": provider_command_fingerprint(adapter, "review")}
        payload["checked_at"] = time.time() - DEFAULT_LIVE_ACCEPTANCE_TTL_SECONDS - 1
        store.add_audit_event("provider.live_acceptance", payload)
    finally:
        store.close()

    default = _capacity_json(project)
    strict = _capacity_json(project, "--require-live-acceptance")

    assert _review_verdict(default)["eligible"] is True
    strict_verdict = _review_verdict(strict)
    assert strict_verdict["eligible"] is False
    assert strict_verdict["reason"].startswith("live_acceptance_stale")
    assert "provider-acceptance --live --provider smoke" in strict_verdict["reason"]


def test_live_acceptance_keyword_is_only_passed_to_the_coordinator_builder_when_it_is_set() -> None:
    # Regression: continue --parallel (live acceptance ignored) must call _build_coordinator exactly as before. A builder with the
    # old signature (tests and wrappers substitute it) used to fail with "unexpected keyword argument 'live_acceptance'".
    def old_signature_builder(args, project, config, store, target, log, parallel=None):
        return ("built", parallel)

    ignored = cli_module._live_acceptance_build_kwargs(cli_module._live_acceptance_mode(argparse.Namespace(), queue=False))
    queue_default = cli_module._live_acceptance_build_kwargs(cli_module._live_acceptance_mode(argparse.Namespace(), queue=True))
    strict = cli_module._live_acceptance_build_kwargs(
        cli_module._live_acceptance_mode(argparse.Namespace(require_live_acceptance=True), queue=True)
    )

    assert ignored == {}
    assert old_signature_builder(None, None, None, None, None, None, parallel="wiring", **ignored) == ("built", "wiring")
    assert queue_default == {"live_acceptance": cli_module.LIVE_ACCEPTANCE_SKIP_FAILED}
    assert strict == {"live_acceptance": cli_module.LIVE_ACCEPTANCE_REQUIRED}
    with pytest.raises(TypeError):
        old_signature_builder(None, None, None, None, None, None, parallel="wiring", **queue_default)  # only queue runs pass it


def test_capacity_rejects_changed_review_command_after_passing_smoke(tmp_path: Path) -> None:
    """A working old reviewer must not qualify its callable but broken replacement."""
    project = _smoke_project(tmp_path)
    adapter = RuntimeCommandAdapter("smoke", (sys.executable, str(tmp_path / "provider.py")), frozenset({"review"}))
    result = run_live_provider_smoke(adapter, timeout_seconds=10)
    assert result.status == "PASS"
    database = project / ".stagemesh" / "stagemesh.sqlite3"
    with contextlib.closing(Store(database)) as store:
        store.migrate()
        record_live_provider_acceptance(store, result)
    assert _review_verdict(_capacity_json(project, "--require-live-acceptance"))["eligible"]

    broken = tmp_path / "replacement.py"
    broken.write_text("raise SystemExit(19)\n", encoding="utf-8")
    assert subprocess.run([sys.executable, str(broken)], check=False).returncode == 19
    config_path = project / ".stagemesh" / "config.json"
    config = json.loads(config_path.read_text())
    config["providers"]["smoke"]["review_command"] = shlex.join([sys.executable, str(broken)])
    config_path.write_text(json.dumps(config), encoding="utf-8")
    # Reopened store and rebuilt adapters model process restart, not cached state.
    for flags in [(), ("--require-live-acceptance",)]:
        data = _capacity_json(project, *flags)
        verdict = _review_verdict(data)
        assert verdict["eligible"] is False
        assert verdict["reason"].startswith("live_acceptance_command_changed")
        assert data["providers"][0]["live_status"]["state"] == "stale"

    replacement = RuntimeCommandAdapter("smoke", (sys.executable, str(broken)), frozenset({"review"}))
    failed = run_live_provider_smoke(replacement, timeout_seconds=10)
    assert failed.status == "FAIL"
    with contextlib.closing(Store(database)) as store:
        store.migrate()
        record_live_provider_acceptance(store, failed)
    assert not _review_verdict(_capacity_json(project, "--require-live-acceptance"))["eligible"]
    broken.write_text("print('{\"decision\":\"PASS\"}')\n", encoding="utf-8")
    refreshed = run_live_provider_smoke(replacement, timeout_seconds=10)
    assert refreshed.status == "PASS"
    with contextlib.closing(Store(database)) as store:
        store.migrate()
        record_live_provider_acceptance(store, refreshed)
    assert _review_verdict(_capacity_json(project, "--require-live-acceptance"))["eligible"]


def test_command_receipt_is_stage_specific_and_legacy_receipts_are_unproven(tmp_path: Path) -> None:
    from dataclasses import replace

    original = RuntimeCommandAdapter("stages", (sys.executable, "-c", "pass"))
    receipt = LiveProviderSmokeResult(
        "PASS", "stages", ExecutionStatus.SUCCEEDED, "candidate", True, True, True,
        True, True, True, None,
        command_fingerprints={stage: provider_command_fingerprint(original, stage) for stage in ("code", "review")},
    )
    changed = replace(original, review_command=(sys.executable, "-c", "raise SystemExit(19)"))
    with contextlib.closing(Store(tmp_path / "state.sqlite3")) as store:
        store.migrate()
        record_live_provider_acceptance(store, receipt)
        assert live_provider_readiness(store, "stages", "code", adapter=changed)[0]
        assert live_provider_readiness(store, "stages", "review", adapter=changed)[1].startswith("live_acceptance_command_changed")
        record_live_provider_acceptance(store, replace(receipt, command_fingerprints={}))
        assert live_provider_readiness(store, "stages", "code", adapter=original)[1].startswith("live_acceptance_unproven")


def test_command_fingerprint_preserves_arguments_case_and_executable_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from stagemesh import provider_acceptance

    adapter = RuntimeCommandAdapter("command", (sys.executable, "-c", "print('Value')"))
    initial = provider_command_fingerprint(adapter, "review")
    assert initial and len(initial) == 64
    assert provider_command_fingerprint(replace(adapter, command=(sys.executable, "-c", "print('value')")), "review") != initial
    # Same configured argv resolving to another binary must invalidate the receipt.
    monkeypatch.setattr(provider_acceptance.shutil, "which", lambda _name: str(tmp_path / "other-python"))
    assert provider_command_fingerprint(adapter, "review") != initial


def test_smoke_does_not_bind_a_command_that_changes_during_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from stagemesh import provider_acceptance

    class ChangingAdapter:
        name = "changing"
        command = (sys.executable, "-c", "pass")

    adapter = ChangingAdapter()

    def run(*_args, **_kwargs):
        adapter.command = (sys.executable, "-c", "raise SystemExit(19)")
        return LiveProviderSmokeResult("PASS", adapter.name, ExecutionStatus.SUCCEEDED,
                                       "candidate", True, True, True, True, True, True, None)

    monkeypatch.setattr(provider_acceptance, "_run_live_provider_smoke", run)
    assert run_live_provider_smoke(adapter).command_fingerprints == {}


@pytest.mark.parametrize('provider', ['first', 'second', 'independent'])
def test_dispatch_qualification_checks_complete_recorded_lineage(tmp_path, monkeypatch, provider):
    from contextlib import closing
    from types import SimpleNamespace

    from test_distinct_review_roles import recorded_repair_lineage
    from test_provider_operations import inputs, reserve

    from stagemesh import provider_acceptance as acceptance
    from stagemesh.provider_operations import OperationRefusal

    with closing(recorded_repair_lineage(tmp_path)) as store:
        intent = reserve(store, inputs('REVIEW_NORMAL', candidate_sha='e' * 40), provider=provider)
        monkeypatch.setattr(acceptance, 'require_dispatch_readiness', lambda *args, **kwargs: {'synthetic': True, 'executable': str(tmp_path / 'review-process-double.exe')})
        adapter = SimpleNamespace(command=[provider, '--synthetic'])
        if provider != 'independent':
            with pytest.raises(OperationRefusal, match='operation_review_not_independent'):
                acceptance.record_dispatch_qualification(store, intent, adapter=adapter, capability='review')
            assert not store.conn.execute("SELECT 1 FROM audit_events WHERE event_type='provider.dispatch_qualification'").fetchone()
        else:
            proof = acceptance.record_dispatch_qualification(store, intent, adapter=adapter, capability='review')
            assert proof['implementation_identity']['providers'] == ['first', 'repair', 'second']
            assert len(proof['implementation_identity']['lineage_origins']) == 3


def test_legacy_identity_survives_sequential_normal_adverse_qualifications(tmp_path, monkeypatch):
    from contextlib import closing
    from types import SimpleNamespace

    from test_provider_operations import inputs, reserve

    from stagemesh import provider_acceptance as acceptance
    from stagemesh.domain import ExecutionKind, ExecutionStatus
    from stagemesh.persistence import Store
    from stagemesh.provider_operations import finish_attempt
    from stagemesh.review_identity import command_snapshot, record_implementation_identity

    with closing(Store(tmp_path / 'legacy.db')) as store:
        store.migrate()
        store.upsert_task('work', source='github', source_id='1')
        candidate = 'd' * 40
        execution = store.start_execution(task_id='1', claim_id=None, kind=ExecutionKind.IMPLEMENTATION, candidate_sha=candidate, actor='legacy')
        store.conn.execute('UPDATE executions SET executable=? WHERE id=?', (str(tmp_path / 'legacy-process-double.exe'), execution))
        store.conn.commit()
        store.finish_execution(execution, ExecutionStatus.SUCCEEDED, candidate)
        store.add_candidate('1', candidate, 'legacy', True)
        record_implementation_identity(store, '1', candidate, execution, command_snapshot('legacy', ['legacy']))
        monkeypatch.setattr(acceptance, 'require_dispatch_readiness', lambda *args, **kwargs: {'synthetic': True, 'executable': str(tmp_path / 'review-process-double.exe')})
        for role, provider in [('REVIEW_NORMAL', 'normal'), ('REVIEW_ADVERSE', 'adverse')]:
            intent = reserve(store, inputs(role, candidate_sha=candidate), provider=provider)
            adapter = SimpleNamespace(command=[provider, '--synthetic'])
            proof = acceptance.record_dispatch_qualification(store, intent, adapter=adapter, capability='review')
            assert proof['implementation_identity']['providers'] == ['legacy']
            finish_attempt(store, intent, ExecutionStatus.SUCCEEDED, candidate_sha=candidate)


@pytest.mark.parametrize('boundary', ['readiness', 'dispatch'])
def test_same_path_executable_replacement_requires_requalification(tmp_path, monkeypatch, boundary):
    import os

    from test_provider_operations import inputs

    from stagemesh import provider_acceptance as acceptance
    from stagemesh.provider_operations import OperationRefusal, reserve_attempt
    from stagemesh.review_identity import command_snapshot

    executable = tmp_path / 'synthetic.exe'
    executable.write_bytes(b'first executable bytes')
    monkeypatch.setattr(acceptance, '_dispatch_executable', lambda *_: str(executable))
    adapter = RuntimeCommandAdapter('synthetic', (str(executable), '--synthetic'))
    with contextlib.closing(Store(tmp_path / 'bytes.db')) as store:
        store.migrate()
        store.upsert_task('work', source='github', source_id='1')
        _dispatch_receipt(store, adapter)
        intent = reserve_attempt(store, inputs(), claim_id=None, command=command_snapshot(adapter.name, adapter.command)) if boundary == 'dispatch' else None
        original = executable.stat()
        executable.write_bytes(b'other executable bytes')
        os.utime(executable, ns=(original.st_atime_ns, original.st_mtime_ns))
        before = list(store.conn.iterdump())
        with pytest.raises(OperationRefusal, match='provider_qualification_command_changed'):
            if intent is None:
                acceptance.require_dispatch_readiness(store, adapter.name, 'code', adapter=adapter)
            else:
                acceptance.record_dispatch_qualification(store, intent, adapter=adapter, capability='code')
        assert list(store.conn.iterdump()) == before
        _dispatch_receipt(store, adapter)
        assert acceptance.require_dispatch_readiness(store, adapter.name, 'code', adapter=adapter)['status'] == 'PASS'
        if intent is not None:
            assert acceptance.record_dispatch_qualification(store, intent, adapter=adapter, capability='code')['status'] == 'PASS'


@pytest.mark.parametrize('defect', ['missing', 'directory', 'unreadable', 'changed_while_hashing'])
def test_executable_byte_snapshot_fails_closed(tmp_path, monkeypatch, defect):
    from stagemesh import provider_acceptance as acceptance
    from stagemesh import providers

    executable = tmp_path / 'synthetic.exe'
    executable.write_bytes(b'original bytes')
    monkeypatch.setattr(acceptance, '_dispatch_executable', lambda *_: str(executable))
    adapter = RuntimeCommandAdapter('synthetic', (str(executable),))
    assert acceptance.provider_command_fingerprint(adapter, 'code') is not None
    if defect == 'missing':
        executable.unlink()
    elif defect == 'directory':
        executable.unlink()
        executable.mkdir()
    elif defect == 'unreadable':
        original_open = Path.open

        def denied(path, *args, **kwargs):
            if path == executable:
                raise PermissionError('synthetic unreadable executable')
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, 'open', denied)
    else:
        original_fstat = providers.os.fstat
        calls = []

        def changed(fd):
            value = original_fstat(fd)
            calls.append(fd)
            if len(calls) == 1:
                executable.write_bytes(b'changed executable bytes')
            return value

        monkeypatch.setattr(providers.os, 'fstat', changed)
    assert acceptance.provider_command_fingerprint(adapter, 'code') is None


@pytest.mark.parametrize('origin', ['first', 'second', 'repair'])
def test_dispatch_allows_shared_executable_with_distinct_command_identity_after_reservation(tmp_path, monkeypatch, origin):
    from test_distinct_review_roles import recorded_repair_lineage
    from test_provider_operations import inputs, reserve

    from stagemesh import provider_acceptance as acceptance
    from stagemesh.review_identity import (
        command_snapshot,
        require_independent_implementation_lineage,
    )

    with contextlib.closing(recorded_repair_lineage(tmp_path)) as store:
        adapter = RuntimeCommandAdapter('different', ('different', '--synthetic'))
        require_independent_implementation_lineage(store, '1', 'e' * 40, command_snapshot(adapter.name, adapter.command),
            executable=str(tmp_path / 'independent.exe'), require_executable=True)
        intent = reserve(store, inputs('REVIEW_NORMAL', candidate_sha='e' * 40), provider=adapter.name)
        monkeypatch.setattr(acceptance, 'require_dispatch_readiness', lambda *args, **kwargs: {'executable': str(tmp_path / (origin + '.exe'))})
        before = store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='provider.dispatch_qualification'").fetchone()[0]
        qualified = acceptance.record_dispatch_qualification(store, intent, adapter=adapter, capability='review')
        assert qualified['implementation_identity']['reviewer_executable'] == str(tmp_path / (origin + '.exe'))
        assert store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='provider.dispatch_qualification'").fetchone()[0] == before + 1


def test_failed_started_candidate_contributor_can_use_bound_qualification_executable(tmp_path, monkeypatch):
    from test_provider_operations import inputs, reserve

    from stagemesh import provider_acceptance as acceptance
    from stagemesh.provider_operations import finish_attempt
    from stagemesh.review_identity import (
        command_snapshot,
        record_implementation_identity,
        require_independent_implementation_lineage,
    )

    with contextlib.closing(Store(tmp_path / 'qualified-origin.db')) as store:
        store.migrate()
        store.upsert_task('work', source='github', source_id='1')
        monkeypatch.setattr(acceptance, 'require_dispatch_readiness', lambda store, provider, capability, **kwargs: {
            'version': 1, 'provider': provider, 'capability': capability, 'status': 'PASS',
            'executable': str(tmp_path / (provider + '.exe')),
        })
        for provider, status in [('first', ExecutionStatus.FAILED), ('second', ExecutionStatus.SUCCEEDED)]:
            intent = reserve(store, inputs(), provider=provider)
            adapter = RuntimeCommandAdapter(provider, (provider, '--synthetic'))
            acceptance.record_dispatch_qualification(store, intent, adapter=adapter, capability='code')
            if status == ExecutionStatus.SUCCEEDED:
                store.add_candidate('1', 'd' * 40, provider, True)
            finish_attempt(store, intent, status, result='synthetic terminal proof', candidate_sha='d' * 40 if status == ExecutionStatus.SUCCEEDED else None)
            if status == ExecutionStatus.SUCCEEDED:
                record_implementation_identity(store, '1', 'd' * 40, intent.execution_id, command_snapshot(provider, adapter.command))
        reviewer = command_snapshot('reviewer', ['reviewer'])
        proof = require_independent_implementation_lineage(store, '1', 'd' * 40, reviewer,
            executable=str(tmp_path / 'reviewer.exe'), require_executable=True)
        assert len(proof['executable_origins']) == 2
        shared = require_independent_implementation_lineage(store, '1', 'd' * 40, reviewer,
            executable=str(tmp_path / 'first.exe'), require_executable=True)
        assert shared['reviewer_executable'] == str(tmp_path / 'first.exe')


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launches batch files through cmd.exe")
@pytest.mark.parametrize("batch_suffix", [".bat", ".cmd"])
def test_governed_review_preserves_shared_windows_batch_host_provenance(tmp_path, monkeypatch, batch_suffix):
    from test_provider_operations import inputs

    from stagemesh import provider_acceptance as acceptance
    from stagemesh import provider_operations as operations
    from stagemesh import provider_review_operations as review_operations
    from stagemesh.process_identity import popen_identity
    from stagemesh.review_identity import command_snapshot, record_implementation_identity

    implementation = tmp_path / "implementation.cmd"
    reviewer = tmp_path / ("reviewer" + batch_suffix)
    for script in (implementation, reviewer):
        script.write_text("@echo off\nset /p fixture_line=\n", encoding="utf-8")
    builder = RuntimeCommandAdapter("fixture-builder", (str(implementation),))
    checker = RuntimeCommandAdapter("fixture-reviewer", (str(reviewer),))
    candidate = "d" * 40

    def observe_batch(script):
        with subprocess.Popen(
            [str(script)], cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        ) as child:
            identity = popen_identity(child)
            child.communicate("fixture line\n", timeout=10)
            assert child.returncode == 0 and identity.is_known
            return identity

    with contextlib.closing(Store(tmp_path / "batch-review.db")) as store:
        store.migrate()
        store.upsert_task("fixture work", source="github", source_id="1")
        _dispatch_receipt(store, builder)
        builder_command = command_snapshot(builder.name, builder.command)
        operation = operations.reserve_attempt(store, inputs(), claim_id=None, command=builder_command)
        proof = acceptance.record_dispatch_qualification(store, operation, adapter=builder, capability="code", launch_cwd=tmp_path)
        implementation_process = observe_batch(Path(proof["launch_executable"]))
        review_process = observe_batch(reviewer)
        assert Path(implementation_process.executable).name.casefold() == "cmd.exe"
        assert Path(implementation_process.executable).samefile(review_process.executable)
        operations.bind_process(
            store, operation, pid=implementation_process.pid, process_create_time=implementation_process.create_time,
            boot_id=implementation_process.boot_id, executable=implementation_process.executable,
        )
        store.add_candidate("1", candidate, builder.name, True)
        operations.finish_attempt(store, operation, ExecutionStatus.SUCCEEDED, candidate_sha=candidate)
        record_implementation_identity(store, "1", candidate, operation.execution_id, builder_command)

        _dispatch_receipt(store, checker)
        review_command = command_snapshot(checker.name, checker.command)
        review_inputs = inputs("REVIEW_NORMAL", candidate_sha=candidate)
        def current_review_inputs(*args):
            return review_inputs
        monkeypatch.setattr(review_operations, "current_review_inputs", current_review_inputs)
        token = review_operations.enter_review(store, tmp_path, "1", candidate, "normal")
        try:
            review = review_operations.reserve_review(
                store, tmp_path, "1", candidate, review_command, adapter=checker, launch_cwd=tmp_path,
            )
            assert review is not None and review.execution_id != operation.execution_id
            qualification = acceptance.record_dispatch_qualification(
                store, review, adapter=checker, capability="review", launch_cwd=tmp_path,
            )
            identity = qualification["implementation_identity"]
            assert any(Path(path).samefile(review_process.executable) for path in identity["reviewer_executables"])
            assert any(Path(path).samefile(implementation_process.executable)
                       for path in identity["executable_origins"][0]["executables"])
        finally:
            review_operations.leave_review(token)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux kernel shebang handling and procfs")
@pytest.mark.parametrize(
    ("builder_is_script", "bind_builder_process"), [(True, True), (False, True), (True, False)],
    ids=["script-to-script", "direct-to-script", "qualified-script-after-file-change"],
)
def test_governed_review_preserves_shared_linux_script_host_provenance(
    tmp_path, monkeypatch, builder_is_script, bind_builder_process,
):
    from test_provider_operations import inputs

    from stagemesh import provider_acceptance as acceptance
    from stagemesh import provider_operations as operations
    from stagemesh import provider_review_operations as review_operations
    from stagemesh.process_identity import popen_identity
    from stagemesh.review_identity import command_snapshot, record_implementation_identity

    interpreter = Path(sys.executable).resolve(strict=True)
    builder_script = tmp_path / "fixture-builder"
    reviewer_script = tmp_path / "fixture-reviewer"
    for script in (builder_script, reviewer_script):
        script.write_text(f"#!{interpreter}\ninput()\n", encoding="utf-8")
        script.chmod(0o700)
    builder_argv = (str(builder_script),) if builder_is_script else (str(interpreter), "-c", "input()")
    builder = RuntimeCommandAdapter("fixture-builder", builder_argv)
    reviewer = RuntimeCommandAdapter("fixture-reviewer", (str(reviewer_script),))
    candidate = "d" * 40

    def observe(argv):
        with subprocess.Popen(argv, cwd=tmp_path, stdin=subprocess.PIPE, text=True) as process:
            identity = popen_identity(process)
            process.communicate("fixture line\n", timeout=10)
            assert process.returncode == 0 and identity.is_known
            assert interpreter.samefile(identity.executable)
            return identity

    database = tmp_path / "linux-script-review.db"
    with contextlib.closing(Store(database)) as store:
        store.migrate()
        store.upsert_task("fixture work", source="github", source_id="1")
        _dispatch_receipt(store, builder)
        builder_command = command_snapshot(builder.name, builder.command)
        implementation = operations.reserve_attempt(store, inputs(), claim_id=None, command=builder_command)
        proof = acceptance.record_dispatch_qualification(store, implementation, adapter=builder, capability="code", launch_cwd=tmp_path)
        process = observe([proof["launch_executable"], *builder_argv[1:]])
        observe(reviewer.command)
        if builder_is_script:
            assert interpreter.samefile(proof["linux_script_interpreter"])
        if bind_builder_process:
            operations.bind_process(store, implementation, pid=process.pid, process_create_time=process.create_time,
                boot_id=process.boot_id, executable=process.executable)
        store.add_candidate("1", candidate, builder.name, True)
        operations.finish_attempt(store, implementation, ExecutionStatus.SUCCEEDED, candidate_sha=candidate)
        record_implementation_identity(store, "1", candidate, implementation.execution_id, builder_command)
    if not bind_builder_process:
        # This synthetic ledger variant uses only the qualification receipt for launch identity.
        builder_script.write_text("fixture source changed after dispatch\n", encoding="utf-8")
    with contextlib.closing(Store(database)) as store:
        store.migrate()
        _dispatch_receipt(store, reviewer)
        reviewer_command = command_snapshot(reviewer.name, reviewer.command)
        review_inputs = inputs("REVIEW_NORMAL", candidate_sha=candidate)

        def current_review_inputs(*args):
            return review_inputs

        monkeypatch.setattr(review_operations, "current_review_inputs", current_review_inputs)
        token = review_operations.enter_review(store, tmp_path, "1", candidate, "normal")
        try:
            review = review_operations.reserve_review(
                store, tmp_path, "1", candidate, reviewer_command, adapter=reviewer, launch_cwd=tmp_path,
            )
            assert review is not None and review.execution_id != implementation.execution_id
            qualification = acceptance.record_dispatch_qualification(
                store, review, adapter=reviewer, capability="review", launch_cwd=tmp_path,
            )
            identity = qualification["implementation_identity"]
            assert str(interpreter) in identity["reviewer_executables"]
            assert str(interpreter) in identity["executable_origins"][0]["executables"]
        finally:
            review_operations.leave_review(token)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux interpreter path resolution")
def test_linux_direct_script_readiness_binds_interpreter_symlink_target(tmp_path):
    from stagemesh import provider_acceptance as acceptance
    from stagemesh.provider_operations import OperationRefusal

    interpreter = tmp_path / "fixture-interpreter"
    interpreter.symlink_to(Path(sys.executable).resolve(strict=True))
    launcher = tmp_path / "fixture-script"
    launcher.write_text(f"#! \t{interpreter} -u\ninput()\n", encoding="utf-8")
    launcher.chmod(0o700)
    adapter = RuntimeCommandAdapter("fixture-script", (str(launcher),))

    with contextlib.closing(Store(tmp_path / "linux-host-readiness.db")) as store:
        store.migrate()
        _dispatch_receipt(store, adapter)
        proof = acceptance.require_dispatch_readiness(store, adapter.name, "review", adapter=adapter)
        assert Path(proof["linux_script_interpreter"]).samefile(sys.executable)
        interpreter.unlink()
        interpreter.symlink_to("/bin/sh")
        with pytest.raises(OperationRefusal, match="provider_qualification_command_changed"):
            acceptance.require_dispatch_readiness(store, adapter.name, "review", adapter=adapter)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (GitError("Permission denied"), "provider_smoke_git_permission_denied"),
        (GitError("init failed"), "provider_smoke_git_error"),
        (GitIdentityError("private identity"), "provider_smoke_git_identity_invalid"),
    ],
)
def test_fixture_setup_failure_is_reported_before_dispatch(monkeypatch, error, reason) -> None:
    def fail_setup(project: Path) -> None:
        raise error

    monkeypatch.setattr("stagemesh.provider_acceptance._prepare_smoke_project", fail_setup)
    adapter = SimpleNamespace(
        name="fixture", capabilities={"code", "review"},
        check_capacity=lambda: CapacityKind.AVAILABLE,
    )
    result = run_live_provider_smoke(adapter, timeout_seconds=12)
    assert result.status == "FAIL"
    assert result.failure_reason == reason
    assert result.execution_status == ExecutionStatus.FAILED
    assert not result.implementation_checked and not result.review_checked
    assert not result.implementation_ready and not result.review_ready
    assert result.candidate_sha is None
    assert result.timeout_seconds == 12
