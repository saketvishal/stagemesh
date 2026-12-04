from __future__ import annotations

import json
import os
import shlex
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from stagemesh import cli, config_edit, operator_control, provider_model_pin
from stagemesh.api_server import ActivityApi, make_server
from stagemesh.domain import ExecutionKind, ExecutionStatus, TaskStatus
from stagemesh.operator_control import CONTROL_CONTRACT, OperatorControl
from stagemesh.persistence import Store

TOKEN = "operator-api-token"


@pytest.fixture
def control_db(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "state.sqlite3"
    store = Store(path)
    store.migrate()
    task_id = store.upsert_task("blocked task", source_id="control-api-task")
    store.block_task(task_id)
    store.close()
    return path, task_id


def _api(path: Path, *, enabled: bool = True) -> tuple[ActivityApi, OperatorControl]:
    control = OperatorControl("project-a", "0123456789abcdef", now=lambda: 100.0)
    api = ActivityApi(path, TOKEN, control=control if enabled else None)
    api.bind(12345)
    return api, control


def _headers(control: OperatorControl, body: bytes = b"", **changes: str) -> dict[str, str]:
    headers = {
        "Host": "127.0.0.1:12345",
        "Origin": "http://127.0.0.1:12345",
        "Authorization": f"Bearer {TOKEN}",
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "X-Stagemesh-Control": control.csrf_token,
    }
    headers.update(changes)
    return headers


def _call(
    api: ActivityApi,
    method: str,
    target: str,
    headers: dict[str, str],
    body: bytes = b"",
) -> tuple[int, dict]:
    status, raw, _extra = api.handle(method, target, headers, body)
    return status, json.loads(raw)


@pytest.fixture
def pin_control(tmp_path):
    project = tmp_path / "project"
    config = project / ".stagemesh" / "config.json"
    config.parent.mkdir(parents=True)
    executable = tmp_path / ("codex.exe" if os.name == "nt" else "codex")
    executable.write_bytes(b"inert executable fixture")
    executable.chmod(0o755)
    config.write_text(json.dumps({
        "providers": {"codex": {
            "command": "codex exec --model default-model",
            "review_command": shlex.join((str(executable), "exec", "--model", "old-model")),
        }},
        "authorization": {"unattended_providers": ["codex"]},
        "unrelated": "preserve",
    }), encoding="utf-8")
    database = cli.db_path(project)
    store = Store(database)
    store.migrate()
    store.close()
    control = cli._operator_control(project, True)
    now = [100.0]
    control._now = lambda: now[0]
    api = ActivityApi(database, TOKEN, control=control)
    api.bind(12345)

    def request(action, data):
        body = json.dumps(data).encode()
        return _call(api, "POST", "/api/v1/control/" + action, _headers(control, body), body)

    return config, executable, now, api, control, request


def _pin_request(model="new-model", key="pin"):
    return {"action": "provider_pin_model", "stage": "REVIEW", "model": model, "idempotency_key": key}


def test_model_pin_uses_read_only_review_then_exact_replayable_save(pin_control):
    config, executable, _now, api, control, request = pin_control
    original = config.read_bytes()
    before = set(config.parent.iterdir())
    assert "provider_pin_model" in _call(api, "GET", "/api/v1/control", _headers(control))[1]["actions"]
    status, plan = request("plan", _pin_request())
    assert status == 200 and plan["target"] == "provider:codex:REVIEW"
    assert plan["model_pin"] == {
        "provider": "codex", "stage": "REVIEW", "old_model_id": "old-model",
        "new_model_id": "new-model", "model_status": "OPERATOR_SPECIFIED_UNVERIFIED",
    }
    assert str(executable) not in json.dumps(plan)
    assert config.read_bytes() == original and set(config.parent.iterdir()) == before

    confirmation = {"intent": plan["intent"]}
    status, receipt = request("confirm", confirmation)
    assert status == 200 and receipt["result"]["status"] == "SAVED"
    assert receipt["result"]["new_model_id"] == "new-model"
    assert request("confirm", confirmation) == (200, {**receipt, "replayed": True})
    assert _call(api, "GET", "/api/v1/control/receipt?idempotency_key=pin", _headers(control)) == (200, receipt)
    updated = json.loads(original)
    updated["providers"]["codex"]["review_command"] = shlex.join((str(executable), "exec", "--model", "new-model"))
    assert json.loads(config.read_bytes()) == updated
    assert [p.read_bytes() for p in config.parent.glob("config.json.bak*")] == [original]
    _, other_plan = request("plan", _pin_request("different-model"))
    status, refused = request("confirm", {"intent": other_plan["intent"]})
    assert status == 409 and refused["error"]["code"] == "idempotency_conflict"


@pytest.mark.parametrize(("drift", "cut"), (
    ("expired", 1), ("expired", 3), ("expired", 5), ("executable", 1), ("executable", 4),
    ("revoked", 1), ("marker", 1), ("staged_bytes", 2), ("staged_bytes", 4), ("staged_bytes", 5),
))
def test_model_pin_checks_exact_authority_at_final_swap(pin_control, monkeypatch, drift, cut):
    config, executable, now, api, control, request = pin_control
    original = config.read_bytes()
    status, plan = request("plan", _pin_request())
    assert status == 200
    check = config_edit._ConfigEdit._check_original_identity
    checks = 0
    revoked = json.loads(original)
    revoked["authorization"]["unattended_providers"] = []

    def drift_at_swap(edit):
        nonlocal checks
        check(edit)
        checks += 1
        if checks != cut:
            return
        if drift == "expired":
            now[0] = plan["expires_at"] + 1
        elif drift == "executable":
            executable.write_bytes(b"changed immediately before publication")
        elif drift == "revoked":
            config.write_text(json.dumps(revoked), encoding="utf-8")
        elif drift == "staged_bytes":
            (staged,) = config.parent.glob(".config.json.*.tmp")
            data = json.loads(staged.read_bytes())
            data["unrelated"] = "changed at the publication boundary"
            staged.write_text(json.dumps(data), encoding="utf-8")
        else:
            store = Store(cli.db_path(config.parents[1]))
            try:
                with store.conn:
                    store.conn.execute("DELETE FROM audit_events WHERE event_type=?", (operator_control._PIN_PUBLICATION_EVENT,))
            finally:
                store.close()

    monkeypatch.setattr(config_edit._ConfigEdit, "_check_original_identity", drift_at_swap)
    status, refused = request("confirm", {"intent": plan["intent"]})
    assert checks >= cut and status == 409
    assert refused["error"]["code"] == {
        "expired": "expired_intent", "executable": "stale_intent",
        "revoked": "stale_intent", "marker": "publication_unverifiable",
        "staged_bytes": "stale_intent" if cut == 5 else "publication_unverifiable",
    }[drift]
    expected = json.dumps(revoked).encode() if drift == "revoked" else original
    assert config.read_bytes() == expected and not config.with_suffix(".json.bak").exists()
    assert _call(api, "GET", "/api/v1/control/receipt?idempotency_key=pin", _headers(control))[0] == 404


def test_exact_model_pin_publication_recovers_if_receipt_recording_fails(pin_control, monkeypatch):
    config, _executable, _now, api, control, request = pin_control
    status, plan = request("plan", _pin_request())
    assert status == 200
    record_audit = operator_control.record_audit

    def fail_receipt(store, event, payload):
        if event == operator_control.CONTROL_RECEIPT_EVENT:
            raise OSError("synthetic final receipt write failure")
        return record_audit(store, event, payload)

    monkeypatch.setattr(operator_control, "record_audit", fail_receipt)
    confirmation = {"intent": plan["intent"]}
    assert request("confirm", confirmation)[0] == 503
    published = config.read_bytes()
    assert "new-model" in json.loads(published)["providers"]["codex"]["review_command"]
    status, recovered = _call(api, "GET", "/api/v1/control/receipt?idempotency_key=pin", _headers(control))
    assert status == 200 and recovered["result"]["status"] == "SAVED"
    assert request("confirm", confirmation) == (200, {**recovered, "replayed": True})
    assert len(list(config.parent.glob("config.json.bak*"))) == 1

    # A byte-identical external replacement is not the witnessed staged config.
    unrelated = config.with_name("unrelated.json")
    unrelated.write_bytes(published)
    unrelated.replace(config)
    assert _call(api, "GET", "/api/v1/control/receipt?idempotency_key=pin", _headers(control))[0] == 404
    status, refused = request("confirm", confirmation)
    assert status == 409 and refused["error"]["code"] == "publication_unverifiable"
    assert len(list(config.parent.glob("config.json.bak*"))) == 1


def test_model_pin_refuses_staged_bytes_that_no_longer_match_the_plan(pin_control, monkeypatch):
    config, _executable, _now, api, control, request = pin_control
    original = config.read_bytes()
    status, plan = request("plan", _pin_request())
    assert status == 200
    prepare = operator_control._PinPublicationGuard.prepare

    def change_staged_file(guard, staged, expected_digest):
        proposal = json.loads(staged.read_bytes())
        proposal["unrelated"] = "changed after validation"
        staged.write_text(json.dumps(proposal), encoding="utf-8")
        prepare(guard, staged, expected_digest)

    monkeypatch.setattr(operator_control._PinPublicationGuard, "prepare", change_staged_file)
    status, refused = request("confirm", {"intent": plan["intent"]})
    assert status == 409 and refused["error"]["code"] == "publication_unverifiable"
    assert config.read_bytes() == original and not config.with_suffix(".json.bak").exists()
    assert _call(api, "GET", "/api/v1/control/receipt?idempotency_key=pin", _headers(control))[0] == 404


def test_model_pin_checks_installed_file_before_recording_success(pin_control, monkeypatch):
    config, _executable, _now, api, control, request = pin_control
    original = config.read_bytes()
    status, plan = request("plan", _pin_request())
    assert status == 200
    replace = config_edit.os.replace

    def change_installed_file(source, destination):
        replace(source, destination)
        if destination == config:
            installed = json.loads(config.read_bytes())
            installed["unrelated"] = "external edit at the swap"
            config.write_text(json.dumps(installed), encoding="utf-8")

    monkeypatch.setattr(config_edit.os, "replace", change_installed_file)
    status, refused = request("confirm", {"intent": plan["intent"]})
    assert status == 409 and refused["error"]["code"] == "publication_unverifiable"
    assert _call(api, "GET", "/api/v1/control/receipt?idempotency_key=pin", _headers(control))[0] == 404
    assert config.with_suffix(".json.bak").read_bytes() == original
    assert json.loads(config.read_bytes())["unrelated"] == "external edit at the swap"


def test_model_pin_preserves_revocation_during_last_staged_witness_check(pin_control, monkeypatch):
    config, _executable, _now, api, control, request = pin_control
    status, plan = request("plan", _pin_request())
    assert status == 200
    revoked = json.loads(config.read_bytes())
    revoked["authorization"]["unattended_providers"] = []
    replacement = config.with_name("revoked.json")
    replacement.write_text(json.dumps(revoked), encoding="utf-8")
    check_staged = operator_control._PinPublicationGuard.check_staged
    checks = 0

    def revoke_after_staged_witness(guard):
        nonlocal checks
        check_staged(guard)
        checks += 1
        if checks == 2:
            replacement.replace(config)

    monkeypatch.setattr(operator_control._PinPublicationGuard, "check_staged", revoke_after_staged_witness)
    status, refused = request("confirm", {"intent": plan["intent"]})
    assert checks == 2 and status == 409 and refused["error"]["code"] == "stale_intent"
    assert json.loads(config.read_bytes()) == revoked and not config.with_suffix(".json.bak").exists()
    assert _call(api, "GET", "/api/v1/control/receipt?idempotency_key=pin", _headers(control))[0] == 404


@pytest.mark.parametrize("tamper_target", ("original", "staged"))
def test_model_pin_writer_checks_both_files_after_final_publication_callback(pin_control, monkeypatch, tamper_target):
    config, _executable, _now, api, control, request = pin_control
    original = json.loads(config.read_bytes())
    status, plan = request("plan", _pin_request())
    assert status == 200
    check_identity = operator_control._PinPublicationGuard.check_staged_identity
    drifted = False

    def change_file(guard):
        nonlocal drifted
        check_identity(guard)
        path = config if tamper_target == "original" else guard.staged
        changed = json.loads(path.read_bytes())
        changed["unrelated"] = "new owner edit"
        path.write_text(json.dumps(changed), encoding="utf-8")
        drifted = True

    monkeypatch.setattr(operator_control._PinPublicationGuard, "check_staged_identity", change_file)
    status, refused = request("confirm", {"intent": plan["intent"]})
    assert drifted and status == 409 and refused["error"]["code"] == "stale_intent"
    assert _call(api, "GET", "/api/v1/control/receipt?idempotency_key=pin", _headers(control))[0] == 404
    expected = {**original, "unrelated": "new owner edit"} if tamper_target == "original" else original
    assert json.loads(config.read_bytes()) == expected and not config.with_suffix(".json.bak").exists()


def test_unchanged_model_pin_rechecks_original_config_after_plan(pin_control, monkeypatch):
    config, _executable, _now, api, control, request = pin_control
    original = json.loads(config.read_bytes())
    status, plan = request("plan", _pin_request("old-model"))
    assert status == 200
    prepare_plan = provider_model_pin._plan
    replacement = config.with_name("externally-updated.json")
    original["providers"]["codex"]["review_command"] = original["providers"]["codex"]["review_command"].replace(
        "old-model", "different-model",
    )
    replacement.write_text(json.dumps(original), encoding="utf-8")

    def replace_config_after_plan(*args, **kwargs):
        proposal = prepare_plan(*args, **kwargs)
        replacement.replace(config)
        return proposal

    monkeypatch.setattr(provider_model_pin, "_plan", replace_config_after_plan)
    status, refused = request("confirm", {"intent": plan["intent"]})
    assert status == 409 and refused["error"]["code"] == "stale_intent"
    assert _call(api, "GET", "/api/v1/control/receipt?idempotency_key=pin", _headers(control))[0] == 404
    assert json.loads(config.read_bytes()) == original and not config.with_suffix(".json.bak").exists()


@pytest.mark.parametrize("expires_during_check", (False, True))
def test_unchanged_model_pin_checks_expiry_without_a_replacement(pin_control, monkeypatch, expires_during_check):
    config, _executable, now, api, control, request = pin_control
    original = config.read_bytes()
    status, plan = request("plan", _pin_request("old-model"))
    assert status == 200
    check_original = config_edit._ConfigEdit._check_original
    if expires_during_check:
        def expire_after_config_check(edit):
            check_original(edit)
            now[0] = plan["expires_at"] + 1

        monkeypatch.setattr(config_edit._ConfigEdit, "_check_original", expire_after_config_check)
    status, receipt = request("confirm", {"intent": plan["intent"]})
    lookup = _call(api, "GET", "/api/v1/control/receipt?idempotency_key=pin", _headers(control))
    if expires_during_check:
        assert status == 409 and receipt["error"]["code"] == "expired_intent"
        assert lookup[0] == 404
    else:
        assert status == 200 and receipt["result"]["status"] == "UNCHANGED"
        assert lookup == (200, receipt)
    assert config.read_bytes() == original and not config.with_suffix(".json.bak").exists()


def test_control_is_absent_by_default_and_existing_api_stays_read_only(control_db):
    path, _task_id = control_db
    api, control = _api(path, enabled=False)
    before = path.read_bytes()
    body = b'{"action":"queue_pause","idempotency_key":"pause"}'

    status, payload = _call(
        api, "POST", "/api/v1/control/plan", _headers(control, body), body
    )

    assert status == 404 and payload["error"]["code"] == "not_found"
    assert payload["contract"] == CONTROL_CONTRACT
    assert path.read_bytes() == before


def test_capabilities_require_bearer_and_expose_only_bounded_control_contract(control_db):
    path, _task_id = control_db
    api, control = _api(path)
    headers = _headers(control)

    status, payload = _call(api, "GET", "/api/v1/control", headers)
    assert status == 200 and payload["contract"] == CONTROL_CONTRACT
    assert payload["enabled"] is True and payload["project_id"] == "project-a"
    assert payload["actions"] == [
        "queue_pause",
        "queue_resume",
        "release_unknown_execution",
        "task_retry",
    ]
    assert payload["csrf_token"] == control.csrf_token

    headers["Authorization"] = "Bearer wrong"
    assert _call(api, "GET", "/api/v1/control", headers)[0] == 401


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"Origin": ""}, 403),
        ({"Origin": "http://example.test"}, 403),
        ({"X-Stagemesh-Control": "wrong"}, 403),
        ({"Content-Type": "text/plain"}, 415),
        ({"Content-Length": "bad"}, 400),
        ({"Transfer-Encoding": "chunked"}, 400),
    ],
)
def test_plan_fails_closed_on_request_security_boundaries(control_db, change, expected):
    path, _task_id = control_db
    api, control = _api(path)
    body = b'{"action":"queue_pause","idempotency_key":"pause"}'
    headers = _headers(control, body, **change)

    assert _call(api, "POST", "/api/v1/control/plan", headers, body)[0] == expected
    store = Store(path)
    try:
        assert store.conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type='queue.control'"
        ).fetchone()[0] == 0
    finally:
        store.close()


def test_duplicate_json_fields_are_rejected_without_action(control_db):
    path, _task_id = control_db
    api, control = _api(path)
    body = b'{"action":"queue_pause","action":"queue_resume","idempotency_key":"duplicate"}'

    status, payload = _call(
        api, "POST", "/api/v1/control/plan", _headers(control, body), body
    )

    assert status == 400 and payload["error"]["code"] == "invalid_request"


def test_plan_confirm_replay_and_receipt_are_current_project_bound(control_db):
    path, task_id = control_db
    api, control = _api(path)
    request = json.dumps(
        {"action": "task_retry", "task_id": task_id, "idempotency_key": "retry-api"}
    ).encode()
    status, planned = _call(
        api, "POST", "/api/v1/control/plan", _headers(control, request), request
    )
    assert status == 200 and planned["action"] == "task_retry"

    confirmation = json.dumps({"intent": planned["intent"]}).encode()
    status, receipt = _call(
        api,
        "POST",
        "/api/v1/control/confirm",
        _headers(control, confirmation),
        confirmation,
    )
    replay_status, replay = _call(
        api,
        "POST",
        "/api/v1/control/confirm",
        _headers(control, confirmation),
        confirmation,
    )
    lookup_status, lookup = _call(
        api,
        "GET",
        "/api/v1/control/receipt?idempotency_key=retry-api",
        _headers(control),
    )

    assert status == replay_status == lookup_status == 200
    assert receipt["status"] == "ACCEPTED" and receipt["replayed"] is False
    assert replay["replayed"] is True and lookup["idempotency_key"] == "retry-api"
    store = Store(path)
    try:
        assert store.get_task(task_id)["status"] == TaskStatus.OPEN
        assert store.conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type='operator.control.receipt'"
        ).fetchone()[0] == 1
    finally:
        store.close()


def test_unknown_execution_release_api_is_exact_and_durable(control_db):
    path, task_id = control_db
    store = Store(path)
    execution_id = store.start_execution(
        task_id=task_id,
        claim_id=None,
        kind=ExecutionKind.IMPLEMENTATION,
        actor="codex",
    )
    store.close()
    api, control = _api(path)
    request = json.dumps(
        {
            "action": "release_unknown_execution",
            "task_id": task_id,
            "execution_id": execution_id,
            "reason": "checked the operating-system process list; worker is absent",
            "idempotency_key": "release-api",
        }
    ).encode()

    status, planned = _call(
        api, "POST", "/api/v1/control/plan", _headers(control, request), request
    )
    confirmation = json.dumps({"intent": planned["intent"]}).encode()
    confirm_status, receipt = _call(
        api,
        "POST",
        "/api/v1/control/confirm",
        _headers(control, confirmation),
        confirmation,
    )
    lookup_status, lookup = _call(
        api,
        "GET",
        "/api/v1/control/receipt?idempotency_key=release-api",
        _headers(control),
    )

    assert status == confirm_status == lookup_status == 200
    assert planned["target"] == f"execution:{execution_id}"
    assert receipt == lookup and receipt["result"]["outcome"] == "RELEASED_BY_OPERATOR"
    reopened = Store(path)
    try:
        row = reopened.conn.execute(
            "SELECT status FROM executions WHERE id=?", (execution_id,)
        ).fetchone()
        assert row["status"] == ExecutionStatus.FAILED
    finally:
        reopened.close()


def test_real_http_transport_reads_only_bounded_control_bodies(control_db):
    path, task_id = control_db
    control = OperatorControl("project-a", "0123456789abcdef", now=lambda: 100.0)
    httpd, _api_instance = make_server(path, token=TOKEN, control=control)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    body = json.dumps(
        {"action": "task_retry", "task_id": task_id, "idempotency_key": "http-retry"}
    ).encode()
    request = urllib.request.Request(
        base + "/api/v1/control/plan",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Origin": base,
            "Content-Type": "application/json",
            "X-Stagemesh-Control": control.csrf_token,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read())
        assert payload["contract"] == CONTROL_CONTRACT and payload["action"] == "task_retry"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_make_server_preserves_legacy_api_class_constructor(control_db):
    path, _task_id = control_db
    control = OperatorControl("project-a", "0123456789abcdef")

    class LegacyApi(ActivityApi):
        def __init__(self, db_path, token, static_dir=None):
            super().__init__(db_path, token, static_dir)

    httpd, api = make_server(path, token=TOKEN, api_class=LegacyApi, control=control)
    try:
        assert isinstance(api, LegacyApi)
        assert api.control is control
        assert api.launch_tickets is not None
    finally:
        httpd.server_close()
