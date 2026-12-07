"""CLI provider cooldown: quota/auth/rate/no-progress rest the provider (not the task); visible, clearable, expiring."""
from __future__ import annotations

import contextlib
import io
import json
import shlex
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_provider_pool import TASK, Rig

import stagemesh.cli as cli_module
import stagemesh.provider_pool as provider_pool_module
from stagemesh.domain import Stage, TaskStatus
from stagemesh.execution import classify_failure
from stagemesh.provider_cooldown import (
    NO_PROGRESS_THRESHOLD,
    active_cooldowns,
    clear_cooldown,
    format_cooldowns,
    no_progress_streak,
)
from stagemesh.provider_pool import IMPLEMENT, REVIEW

COOLDOWN = 900.0


@pytest.mark.parametrize("auth_first", [False, True])
def test_operator_cooldown_reports_the_controlling_receipt(tmp_path, auth_first):
    from stagemesh.persistence import Store

    now = time.time()
    with contextlib.closing(Store(tmp_path / "cooldown.db")) as store:
        store.migrate()
        auth = {
            "provider": "scripted", "stage": REVIEW, "reason": "authentication_failure",
            "retry_at": now + 60, "provider_output": "sign in again",
        }
        quota = {
            "provider": "scripted", "stage": IMPLEMENT, "reason": "quota_rate_limit",
            "retry_at": now + 3600, "retry_after": "weekly reset", "provider_output": "quota exhausted",
        }
        for receipt in ((auth, quota) if auth_first else (quota, auth)):
            store.add_audit_event("provider.failure", receipt)

        (entry,) = active_cooldowns(store, COOLDOWN, now=now)
        assert entry["failure_class"] == "authentication_failure"
        assert entry["last_error"] == "sign in again"
        assert entry["reset_hint"] is None
        assert "log in" in entry["action"]
        assert entry["retry_at"] == now + 3600

        store.add_audit_event("provider.failure", {
            **quota, "reason": "transient_provider_failure", "retry_at": now + 300,
            "retry_after": None, "provider_output": "temporary outage",
        })
        (entry,) = active_cooldowns(store, COOLDOWN, now=now + 60)
        assert entry["failure_class"] == "quota_rate_limit"
        assert entry["last_error"] == "quota exhausted"
        assert entry["reset_hint"] == "weekly reset"
        assert entry["retry_at"] == now + 3600


def test_old_successful_review_still_supersedes_task_local_failure(tmp_path):
    from test_provider_outage_recovery import pool_for

    from stagemesh.persistence import Store

    store = Store(tmp_path / "recovered.db")
    store.migrate()
    observed = time.time() - 86400
    store.add_audit_event("provider.failure", {
        "task_id": "A", "stage": REVIEW, "provider": "scripted",
        "reason": "review_failure", "retry_at": observed + 7 * 86400,
    })
    store.conn.execute("UPDATE audit_events SET created_at=?", (observed,))
    store.add_audit_event("provider.used", {
        "task_id": "A", "stage": REVIEW, "provider": "scripted", "outcome": "ANSWERED",
    })
    store.conn.execute("UPDATE audit_events SET created_at=? WHERE event_type='provider.used'", (observed + 60,))
    store.conn.commit()
    try:
        assert pool_for().evaluate(store, REVIEW, "A")[0].eligible
    finally:
        store.close()


@pytest.mark.parametrize("invalid", [None, True, "tomorrow", float("nan"), float("inf"), -float("inf"), 10 ** 400])
def test_invalid_recorded_deadline_uses_bounded_backoff_consistently(tmp_path, monkeypatch, invalid):
    from test_provider_outage_recovery import pool_for

    from stagemesh.persistence import Store

    store = Store(tmp_path / "deadline.db")
    store.migrate()
    pool = pool_for(cooldown=COOLDOWN)
    observed = time.time()
    store.add_audit_event("provider.failure", {
        "task_id": "A", "stage": IMPLEMENT, "provider": "scripted",
        "reason": "transient_provider_failure", "retry_at": invalid,
    })
    store.conn.execute("UPDATE audit_events SET created_at=?", (observed,))
    store.conn.commit()
    try:
        deadline = observed + COOLDOWN
        assert not pool.evaluate(store, IMPLEMENT, "A")[0].eligible
        assert pool.next_retry_at(store, IMPLEMENT, "A") == deadline
        assert active_cooldowns(store, COOLDOWN)[0]["retry_at"] == deadline
        monkeypatch.setattr(provider_pool_module, "time", SimpleNamespace(time=lambda: deadline))
        assert pool.evaluate(store, IMPLEMENT, "A")[0].eligible
        assert active_cooldowns(store, COOLDOWN, now=deadline) == []
    finally:
        store.close()


def _rig(tmp_path: Path, modes: dict[str, str]) -> Rig:
    rig = Rig(tmp_path, modes, pools={IMPLEMENT: tuple(modes), REVIEW: tuple(modes)})
    (rig.project / ".stagemesh" / "config.json").write_text(
        json.dumps({
            "providers": {
                name: shlex.join([sys.executable, str(tmp_path / "provider.py"), mode, name]) for name, mode in modes.items()
            },
            "authorization": {"unattended_providers": list(modes)},
        }),
        encoding="utf-8",
    )
    return rig


def _cli(rig: Rig, *argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(rig.project), *argv])
    return code, out.getvalue()


@pytest.mark.parametrize(
    "message,expected",
    [
        ("Your credit balance is too low to access the API", "quota_rate_limit"),
        ("Error: please log in to continue", "authentication_failure"),
        ("Your session has expired, please sign in again", "authentication_failure"),
        ("429 Too Many Requests: rate limit exceeded", "quota_rate_limit"),
        ("authentication_error: not logged in", "authentication_failure"),
        ("HTTP 401", "authentication_failure"),
        ("503 Service Unavailable", "transient_provider_failure"),
        ("API error (status 402 Payment Required): Grok Build usage balance exhausted", "quota_rate_limit"),
    ],
)
def test_provider_level_failures_are_classified_for_cooldown(message: str, expected: str) -> None:
    assert classify_failure(1, stderr=message) == (True, expected)


def test_read_only_codex_startup_rests_provider_across_tasks(tmp_path: Path) -> None:
    from test_provider_outage_recovery import pool_for

    from stagemesh.persistence import Store

    stderr = (
        "2026-12-05T12:00:00.401Z WARN codex: could not update provider state\n"
        "Error: failed to initialize in-process app-server client: Read-only file system (os error 30)"
    )
    is_capacity, reason = classify_failure(1, stderr=stderr)
    assert (is_capacity, reason) == (True, "provider_permission_denied")

    with contextlib.closing(Store(tmp_path / "cooldown.db")) as store:
        store.migrate()
        pool = pool_for(cooldown=COOLDOWN)
        assert pool.evaluate(store, IMPLEMENT, "other-task")[0].eligible
        pool.record_failure(store, IMPLEMENT, TASK, "scripted", reason, provider_output=stderr)
        (verdict,) = pool.evaluate(store, IMPLEMENT, "other-task")
        assert not verdict.eligible
        assert verdict.reason.startswith("provider_cooldown: provider_permission_denied")
        (entry,) = active_cooldowns(store, COOLDOWN)

    assert entry["failure_class"] == "provider_permission_denied"
    assert "writable provider state" in entry["action"]
    assert "clear the cooldown" in entry["action"]


def test_ordinary_code_failures_are_not_provider_cooldown_material() -> None:
    assert classify_failure(1, stderr="AssertionError: expected 1 got 2") == (False, "implementation_failure")
    assert classify_failure(1, stderr='npm ERR! Missing script: "e2e"') == (False, "tool_execution_failure")
    assert classify_failure(1, stderr="OSError: Read-only file system") == (False, "implementation_failure")


def test_auth_failure_enters_cooldown_with_a_full_record_and_the_other_provider_carries_on(tmp_path: Path) -> None:
    rig = _rig(tmp_path, {"provider-a": "auth-fail", "provider-b": "ok"})

    before = time.time()
    rig.tick(2)  # PLAN, IMPLEMENT: provider-a is out of login, provider-b implements

    candidate = rig.store.latest_candidate(TASK)
    assert candidate is not None and candidate["produced_by"] == "provider-b"
    (entry,) = active_cooldowns(rig.store, COOLDOWN)
    assert entry["provider"] == "provider-a" and entry["failure_class"] == "authentication_failure"
    assert entry["stages"] == ["IMPLEMENT"] and entry["first_seen"] >= before - 1 and entry["last_seen"] >= entry["first_seen"]
    assert "not logged in" in entry["last_error"] and entry["seconds_remaining"] > 0
    assert "log in" in entry["action"] and entry["clear_command"] == "stagemesh cooldown clear provider-a"
    assert rig.store.get_task(TASK)["status"] == TaskStatus.OPEN  # the task is not poisoned or blocked
    assert not any(v.eligible for v in rig.pool.evaluate(rig.store, IMPLEMENT, TASK) if v.provider == "provider-a")


def test_quota_cooldown_records_the_reset_hint_and_is_skipped_for_other_tasks(tmp_path: Path) -> None:
    rig = _rig(tmp_path, {"provider-a": "weekly-limit", "provider-b": "ok"})
    rig.tick(2)

    (entry,) = active_cooldowns(rig.store, COOLDOWN)
    assert entry["failure_class"] == "quota_rate_limit" and "resets 1am" in str(entry["reset_hint"])
    assert "wait for the reset (" in entry["action"]
    verdicts = {v.provider: v for v in rig.pool.evaluate(rig.store, IMPLEMENT, None)}  # no task id: the cooldown is provider-wide
    assert not verdicts["provider-a"].eligible and verdicts["provider-a"].reason.startswith("provider_cooldown: quota_rate_limit")
    assert verdicts["provider-b"].eligible


def test_repeated_no_progress_rests_the_provider_but_a_single_one_does_not(tmp_path: Path) -> None:
    rig = _rig(tmp_path, {"provider-a": "ok", "provider-b": "ok"})
    for index in range(NO_PROGRESS_THRESHOLD):
        assert active_cooldowns(rig.store, COOLDOWN) == []
        rig.pool.record_no_progress(rig.store, IMPLEMENT, TASK, "provider-a", next_provider="provider-b", sequence=["provider-a"])
        assert no_progress_streak(rig.store, "provider-a") == (index + 1 if index + 1 < NO_PROGRESS_THRESHOLD else 0)

    (entry,) = active_cooldowns(rig.store, COOLDOWN)
    assert entry["provider"] == "provider-a" and entry["failure_class"] == "repeated_no_progress"
    assert "keeps returning without changes" in entry["action"]
    verdict = next(v for v in rig.pool.evaluate(rig.store, IMPLEMENT, None) if v.provider == "provider-a")
    assert not verdict.eligible and "repeated_no_progress" in verdict.reason
    assert rig.store.get_task(TASK)["status"] == TaskStatus.OPEN  # a rested provider is not a task defect


def test_all_providers_in_cooldown_says_so_clearly_and_burns_no_attempts(tmp_path: Path) -> None:
    rig = _rig(tmp_path, {"provider-a": "ok", "provider-b": "ok"})
    rig.tick(1)  # PLAN
    for name in ("provider-a", "provider-b"):
        rig.pool.record_failure(rig.store, IMPLEMENT, TASK, name, "authentication_failure", provider_output="not logged in")
    executions = rig.store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0]

    ok, message, _impl, _review = rig.pool.preflight(rig.store, TASK)
    rig.tick(3)

    assert not ok and "no implementation provider is available" in message
    assert message.count("provider_cooldown: authentication_failure") == 2 and "stagemesh cooldown clear" in message
    assert rig.store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == executions  # no provider was launched
    task = rig.store.get_task(TASK)
    assert task["status"] == TaskStatus.OPEN and task["stage"] == Stage.IMPLEMENT
    assert rig.store.task_remediation_count(TASK, "IMPLEMENT") == 0  # nothing charged to the task


def test_cooldown_is_visible_in_status_doctor_cooldown_command_and_run_banner(tmp_path: Path) -> None:
    rig = _rig(tmp_path, {"provider-a": "auth-fail", "provider-b": "ok"})
    rig.tick(2)

    _, status_text = _cli(rig, "status")
    _, status_json = _cli(rig, "status", "--json")
    _, doctor_text = _cli(rig, "doctor")
    _, doctor_json = _cli(rig, "doctor", "--json")
    _, listing = _cli(rig, "cooldown")
    _, listing_json = _cli(rig, "cooldown", "list", "--json")

    for text in (status_text, doctor_text, listing):
        assert "provider cooldown provider-a: authentication_failure" in text
        assert "log in to the provider CLI" in text and "stagemesh cooldown clear provider-a" in text
    for payload in (json.loads(status_json), json.loads(doctor_json), json.loads(listing_json)):
        assert payload["provider_cooldowns"][0]["provider"] == "provider-a"
    assert "provider cooldown provider-a" in "\n".join(format_cooldowns(active_cooldowns(rig.store, COOLDOWN)))


def test_cooldown_can_be_cleared_after_login_and_expires_on_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _rig(tmp_path, {"provider-a": "auth-fail", "provider-b": "ok"})
    rig.tick(2)
    assert active_cooldowns(rig.store, COOLDOWN)

    code, text = _cli(rig, "cooldown", "clear", "provider-a")  # the operator logged in

    assert code == 0 and "cleared provider cooldown: provider-a" in text
    assert active_cooldowns(rig.store, COOLDOWN) == []
    assert next(v for v in rig.pool.evaluate(rig.store, IMPLEMENT, TASK) if v.provider == "provider-a").eligible
    assert _cli(rig, "cooldown")[1].strip() == "no provider is in cooldown"
    assert clear_cooldown(rig.store, None, COOLDOWN) == []  # nothing left to clear

    rig.pool.record_failure(rig.store, IMPLEMENT, TASK, "provider-a", "authentication_failure")  # fails again after the clear
    assert [item["provider"] for item in active_cooldowns(rig.store, COOLDOWN)] == ["provider-a"]
    assert active_cooldowns(rig.store, COOLDOWN, now=time.time() + COOLDOWN + 1) == []  # deterministic expiry
    monkeypatch.setattr(
        provider_pool_module,
        "time",
        SimpleNamespace(time=lambda: time.time_ns() / 1e9 + COOLDOWN + 1, monotonic=time.monotonic),
    )
    assert next(v for v in rig.pool.evaluate(rig.store, IMPLEMENT, TASK) if v.provider == "provider-a").eligible


def test_grok_style_payment_required_rests_the_provider_and_the_next_provider_implements(tmp_path: Path) -> None:
    """The real dogfood failure: Grok answered 402 'usage balance exhausted', which used to read as a task failure."""
    rig = _rig(tmp_path, {"provider-a": "payment-fail", "provider-b": "ok"})

    rig.tick(2)

    candidate = rig.store.latest_candidate(TASK)
    assert candidate is not None and candidate["produced_by"] == "provider-b"
    (entry,) = active_cooldowns(rig.store, COOLDOWN)
    assert entry["provider"] == "provider-a" and entry["failure_class"] == "quota_rate_limit"
    assert "402 Payment Required" in entry["last_error"] and entry["seconds_remaining"] > 3600  # quota rests for hours
    assert rig.store.get_task(TASK)["status"] == TaskStatus.OPEN


def test_an_unclassified_provider_failure_keeps_its_error_text_for_the_operator(tmp_path: Path) -> None:
    rig = _rig(tmp_path, {"provider-a": "impl-error"})

    rig.tick(2)

    event = next(
        json.loads(r["payload"])
        for r in rig.store.conn.execute("SELECT payload FROM audit_events WHERE event_type='task.implementation_unsuccessful'")
    )
    assert event["reason"] == "implementation_failure" and "AssertionError" in event["provider_output"]
