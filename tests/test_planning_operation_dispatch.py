"""Publication cuts must not turn a completed planning result into another call."""

from dataclasses import replace
import json

import pytest

from stagemesh.domain import ExecutionStatus
from stagemesh.persistence import Store
from stagemesh.provider_operations import (
    OperationInputs,
    OperationRefusal,
    _digest,
    finish_attempt,
    reserve_attempt,
)
from stagemesh.provider_planning_operations import (
    RESULT_EVENT,
    completed_planning_result,
    publish_planning_success,
)
from stagemesh.review_identity import command_snapshot


@pytest.fixture
def ledger(tmp_path):
    store = Store(tmp_path / "state.db")
    store.migrate()
    store.upsert_task("planning", source="github", source_id="5")
    yield store
    store.close()


def inputs(role="PLANNER"):
    return OperationInputs(
        "5",
        "org/repo",
        "a" * 40,
        "b" * 64,
        "c" * 64,
        role,
        "a" * 40,
        "d" * 64 if role == "CHALLENGER" else None,
        None,
        None,
    )


def payload(role="PLANNER"):
    if role == "PLANNER":
        return dict(
            behavior=["Bounded work"],
            non_goals=[],
            affected_paths=["app.py"],
            acceptance_checks=["Check result"],
            decisions=[],
            spec_refs=[],
            contract_hash="b" * 64,
            baseline_sha="a" * 40,
        )
    return dict(
        version=2,
        planning_spec_hash="d" * 64,
        planner_provider="planner",
        challenger_provider="challenger",
        verdict="accept",
        findings=[],
        required_decisions=[],
        decision_requests=[],
    )


def start(store, role="PLANNER", provider=None):
    provider = provider or role.lower()
    return reserve_attempt(
        store,
        inputs(role),
        claim_id=None,
        command=command_snapshot(provider, [provider, "--synthetic"]),
    )


@pytest.mark.parametrize("role", ["PLANNER", "CHALLENGER"])
def test_success_reopens_exact_payload_and_execution_without_new_dispatch(ledger, role):
    intent = start(ledger, role)
    publish_planning_success(ledger, intent, payload(role))
    reopened = Store(ledger.db_path)
    try:
        result = completed_planning_result(reopened, inputs(role))
        assert result.payload == payload(role)
        assert result.command["provider"] == role.lower()
        assert result.execution_id == intent.execution_id
        with pytest.raises(OperationRefusal, match="operation_completed"):
            start(reopened, role, provider="another-provider")
        assert reopened.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 1
    finally:
        reopened.close()


@pytest.mark.parametrize("cut", ["result", "execution", "terminal"])
def test_result_and_terminal_publication_are_atomic_and_same_intent_can_reconcile(
    ledger, monkeypatch, cut
):
    from stagemesh import provider_operations as operations

    intent = start(ledger)
    observer = Store(ledger.db_path)
    add, finish, append = ledger.add_audit_event, ledger.finish_execution, operations._append

    def result_cut(event, value=None):
        answer = add(event, value)
        if event == RESULT_EVENT:
            assert (
                observer.conn.execute(
                    "SELECT COUNT(*) FROM audit_events WHERE event_type=?", (RESULT_EVENT,)
                ).fetchone()[0]
                == 0
            )
            raise OSError("publication cut")
        return answer

    def execution_cut(*args, **kwargs):
        finish(*args, **kwargs)
        raise OSError("publication cut")

    def terminal_cut(*args, **kwargs):
        append(*args, **kwargs)
        raise OSError("publication cut")

    if cut == "result":
        monkeypatch.setattr(ledger, "add_audit_event", result_cut)
    elif cut == "execution":
        monkeypatch.setattr(ledger, "finish_execution", execution_cut)
    else:
        monkeypatch.setattr(operations, "_append", terminal_cut)
    try:
        with pytest.raises(OSError, match="publication cut"):
            publish_planning_success(ledger, intent, payload())
        assert (
            observer.conn.execute("SELECT status FROM executions").fetchone()[0]
            == ExecutionStatus.RUNNING
        )
        with pytest.raises(OperationRefusal, match="operation_unknown"):
            completed_planning_result(observer, inputs())
        monkeypatch.undo()
        publish_planning_success(ledger, intent, payload())
        assert completed_planning_result(observer, inputs()).execution_id == intent.execution_id
    finally:
        observer.close()


@pytest.mark.parametrize("outcome", ["unknown", "failed", "missing_result"])
def test_only_published_success_is_reusable(ledger, outcome):
    intent = start(ledger)
    if outcome == "failed":
        finish_attempt(ledger, intent, ExecutionStatus.FAILED, result="invalid output")
        assert completed_planning_result(ledger, inputs()) is None
    elif outcome == "unknown":
        with pytest.raises(OperationRefusal, match="operation_unknown"):
            completed_planning_result(ledger, inputs())
    else:
        finish_attempt(ledger, intent, ExecutionStatus.SUCCEEDED)
        with pytest.raises(OperationRefusal, match="planning_result_missing"):
            completed_planning_result(ledger, inputs())


@pytest.mark.parametrize(
    "mutation", ["duplicate", "payload", "execution", "kind", "digest", "extra"]
)
def test_corrupt_or_rehashed_result_cannot_be_replayed(ledger, mutation):
    intent = start(ledger)
    publish_planning_success(ledger, intent, payload())
    row = ledger.conn.execute(
        "SELECT * FROM audit_events WHERE event_type=?", (RESULT_EVENT,)
    ).fetchone()
    value = json.loads(row["payload"])
    if mutation == "duplicate":
        ledger.add_audit_event(RESULT_EVENT, value)
    else:
        if mutation == "payload":
            value["payload"]["behavior"] = ["Unapproved replacement"]
        elif mutation == "execution":
            value["execution_id"] = "foreign"
        elif mutation == "kind":
            value["artifact_kind"] = "challenge"
        elif mutation == "digest":
            value["artifact_digest"] = "0" * 64
        else:
            value["approved"] = True
        value["result_digest"] = _digest(
            {key: item for key, item in value.items() if key != "result_digest"}
        )
        ledger.conn.execute(
            "UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(value), row["id"])
        )
        ledger.conn.commit()
    with pytest.raises(OperationRefusal):
        completed_planning_result(ledger, inputs())


def test_repeated_success_publication_is_idempotent(ledger):
    intent = start(ledger)
    publish_planning_success(ledger, intent, payload())
    publish_planning_success(ledger, intent, payload())
    assert (
        ledger.conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?", (RESULT_EVENT,)
        ).fetchone()[0]
        == 1
    )


def test_different_plan_cannot_reuse_result_or_reset_budget(ledger):
    intent = start(ledger, "CHALLENGER")
    publish_planning_success(ledger, intent, payload("CHALLENGER"))
    changed = replace(inputs("CHALLENGER"), plan_digest="e" * 64)
    assert completed_planning_result(ledger, changed) is None
    with pytest.raises(OperationRefusal, match="planning_transition_predecessor_unproven"):
        reserve_attempt(
            ledger, changed, claim_id=None, command=command_snapshot("fallback", ["fallback"])
        )


def test_fallback_and_protocol_correction_share_two_started_attempts(tmp_path):
    import shlex
    import sys
    from test_planning_execution import _script, _governed_config
    from test_run_ready import _project, _run

    script = _script(tmp_path)
    config = _governed_config(script)
    config["providers"]["planner"] = shlex.join(
        [sys.executable, str(script), "authentication-failed"]
    )
    config["providers"]["challenger"] = shlex.join(
        [sys.executable, str(script), "always-invalid-spec-refs"]
    )
    config["providers"]["fallback"] = shlex.join([sys.executable, str(script), "challenger"])
    project = _project(tmp_path, ["T-1"], config=config)
    _, result = _run(project)
    assert result["detail"]["next_action"] == "operation_exhausted", result
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert [
            row[0] for row in store.conn.execute("SELECT actor FROM executions ORDER BY rowid")
        ] == ["planner", "challenger"]
        intents = [
            json.loads(row["payload"])
            for row in store.task_audit_events("provider.operation", "T-1")
        ]
        assert [row["attempt"] for row in intents if row["event"] == "intent"] == [1, 2]
    finally:
        store.close()


def test_intent_cut_blocks_reopened_planning_before_any_replacement(tmp_path, monkeypatch):
    from test_planning_execution import _script, _governed_config
    from test_run_ready import _project, _run
    from stagemesh import planning_execution

    script = _script(tmp_path)
    project = _project(tmp_path, ["T-1"], config=_governed_config(script))
    popen = planning_execution.subprocess.Popen
    retained = []

    def cut(command, *args, **kwargs):
        if str(script) in command:
            retained.append(kwargs["cwd"].parent)
            raise KeyboardInterrupt("committed dispatch cut")
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(planning_execution.subprocess, "Popen", cut)
    try:
        _run(project)
    except KeyboardInterrupt:
        pass
    monkeypatch.undo()
    try:
        _, result = _run(project)
        assert result["detail"]["next_action"] == "operation_unknown", result
        store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
        try:
            assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 1
            assert store.conn.execute("SELECT status FROM executions").fetchone()[0] == "RUNNING"
            events = [
                json.loads(row["payload"])
                for row in store.task_audit_events("provider.operation", "T-1")
            ]
            assert events[-1]["event"] == "terminal" and events[-1]["status"] == "UNKNOWN"
        finally:
            store.close()
    finally:
        for directory in retained:
            planning_execution._cleanup_review_workspace(directory)
            assert not directory.exists()


@pytest.mark.parametrize(
    ("mode", "rounds"), [("revise-until-updated", 1), ("revise-twice-until-updated", 2)]
)
def test_governed_revision_and_rechallenge_have_durable_authorizations(tmp_path, mode, rounds):
    from test_planning_execution import _script, _governed_config
    from test_run_ready import _project, _run
    from stagemesh.provider_planning_operations import AUTH_EVENT

    project = _project(
        tmp_path, ["T-1"], config=_governed_config(_script(tmp_path), challenger_mode=mode)
    )
    _, result = _run(project)
    assert result["detail"]["next_action"] == "obtain_planning_approval", result
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        authorizations = [
            json.loads(row["payload"]) for row in store.task_audit_events(AUTH_EVENT, "T-1")
        ]
        assert [row["reason"] for row in authorizations].count("PLAN_REVISION") == rounds
        assert [row["reason"] for row in authorizations].count("RECHALLENGE") == rounds
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2 + rounds * 2
    finally:
        store.close()


def test_revision_publication_failure_replays_before_provider_selection(tmp_path, monkeypatch):
    from test_planning_execution import _script, _governed_config
    from test_run_ready import _project, _run
    from stagemesh import planning_execution, spec_planning

    project = _project(
        tmp_path,
        ["T-1"],
        config=_governed_config(_script(tmp_path), challenger_mode="revise-until-updated"),
    )

    def cut(path, text):
        raise OSError("revision artifact cut")

    monkeypatch.setattr(spec_planning, "_write_exclusive", cut)
    try:
        _run(project)
    except OSError as exc:
        assert str(exc) == "revision artifact cut"
    monkeypatch.undo()
    original = planning_execution._run_role_once

    def no_repeat(*args, **kwargs):
        assert args[6] != "planner_revision"
        return original(*args, **kwargs)

    monkeypatch.setattr(planning_execution, "_run_role_once", no_repeat)
    _, result = _run(project)
    assert result["detail"]["next_action"] == "obtain_planning_approval", result
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 4
    finally:
        store.close()


@pytest.mark.parametrize("role", ["planner", "challenger"])
def test_actual_dispatch_reservation_is_committed_before_process_start(tmp_path, monkeypatch, role):
    from test_planning_execution import _script, _governed_config
    from test_run_ready import _project, _run
    from stagemesh import planning_execution

    project = _project(tmp_path, ["T-1"], config=_governed_config(_script(tmp_path)))
    popen = planning_execution.subprocess.Popen
    starts = []

    def checked(command, *args, **kwargs):
        # Git and checkout subprocesses share the subprocess module; only inspect provider launches.
        if str(tmp_path / "planning_provider.py") in command:
            observer = Store(project / ".stagemesh" / "stagemesh.sqlite3")
            try:
                rows = [
                    json.loads(row["payload"])
                    for row in observer.task_audit_events("provider.operation", "T-1")
                ]
                intent = [row for row in rows if row["event"] == "intent"][-1]
                starts.append(intent)
                assert (
                    observer.conn.execute(
                        "SELECT status FROM executions WHERE id=?", (intent["execution_id"],)
                    ).fetchone()[0]
                    == "RUNNING"
                )
            finally:
                observer.close()
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(planning_execution.subprocess, "Popen", checked)
    _, result = _run(project)
    assert result["detail"]["next_action"] == "obtain_planning_approval"
    assert any(row["inputs"]["role"] == role.upper() for row in starts)


@pytest.mark.parametrize("role", ["planner", "challenger"])
@pytest.mark.parametrize("change, reason", [
    ("allowlist", "provider_not_authorized"),
    ("repository", "planning_operation_inputs_changed"),
    ("contract", "operation_contract_changed"),
    ("invalid_contract", "planning_authority_invalid"),
])
def test_authority_change_after_reservation_refuses_planning_dispatch(tmp_path, monkeypatch, role, change, reason):
    from test_planning_execution import _governed_config, _script
    from test_run_ready import _project, _run

    from stagemesh import planning_execution, provider_operations

    script = _script(tmp_path)
    config = _governed_config(script)
    project = _project(tmp_path, ["T-1"], config=config)
    config_path = project / ".stagemesh" / "config.json"
    config_text = config_path.read_text(encoding="utf-8")
    contract_path = project / ".stagemesh" / "contracts" / "T-1.json"
    contract_text = contract_path.read_text(encoding="utf-8")
    original_reserve = provider_operations.reserve_attempt
    popen = planning_execution.subprocess.Popen
    starts = []

    def reserve_and_change_authority(store, inputs, *, claim_id, command):
        intent = original_reserve(store, inputs, claim_id=claim_id, command=command)
        if inputs.role == role.upper():
            if change == "allowlist":
                config["authorization"]["unattended_providers"].remove(role)
                config["planning_gate"][f"{role}_provider"] = "fallback"
                config_path.write_text(json.dumps(config), encoding="utf-8")
            elif change == "repository":
                config["github"]["repo"] = "changed-planning"
                config_path.write_text(json.dumps(config), encoding="utf-8")
            elif change == "invalid_contract":
                contract_path.write_text("{broken", encoding="utf-8")
            else:
                contract = json.loads(contract_text)
                contract["objective"] = "Changed after the planning reservation"
                contract_path.write_text(json.dumps(contract), encoding="utf-8")
        return intent

    def track_start(command, *args, **kwargs):
        if str(script) in command:
            starts.append(command[-1])
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(provider_operations, "reserve_attempt", reserve_and_change_authority)
    monkeypatch.setattr(planning_execution.subprocess, "Popen", track_start)
    _, result = _run(project)
    assert starts == ([] if role == "planner" else ["planner"])
    assert result["detail"]["next_action"] == reason, result
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        events = [
            json.loads(row["payload"])
            for row in store.task_audit_events("provider.operation", "T-1")
        ]
        intent, terminal = events[-2:]
        assert intent["event"] == "intent" and intent["inputs"]["role"] == role.upper()
        assert terminal["event"] == "terminal" and terminal["status"] == "NOT_STARTED"
        expected = reason if change == "allowlist" else "planning_dispatch_authority_changed"
        assert terminal["result"] == expected
        execution = store.conn.execute(
            "SELECT status, pid FROM executions WHERE id=?", (intent["execution_id"],)
        ).fetchone()
        assert tuple(execution) == ("FAILED", None)
    finally:
        store.close()

    config_path.write_text(config_text, encoding="utf-8")
    contract_path.write_text(contract_text, encoding="utf-8")
    monkeypatch.setattr(provider_operations, "reserve_attempt", original_reserve)
    _, result = _run(project)
    assert result["detail"]["next_action"] == "obtain_planning_approval", result
    assert starts == ["planner", "challenger"]


@pytest.mark.parametrize("committed", [False, True])
def test_planning_binding_failure_reaps_child_and_preserves_unknown_ownership(
    tmp_path, monkeypatch, committed
):
    from test_planning_execution import _governed_config, _script
    from test_run_ready import _project, _run

    from stagemesh import planning_execution, provider_operations

    script = _script(tmp_path)
    project = _project(tmp_path, ["T-1"], config=_governed_config(script))
    popen = planning_execution.subprocess.Popen
    original_bind = provider_operations.bind_process
    launched = []

    def track_start(command, *args, **kwargs):
        proc = popen(command, *args, **kwargs)
        if str(script) in command:
            launched.append((proc, kwargs["cwd"].parent))
        return proc

    def fail_binding(*args, **kwargs):
        assert launched[-1][0].poll() is None
        if committed:
            original_bind(*args, **kwargs)
        raise OSError("planning process binding cut")

    monkeypatch.setattr(planning_execution.subprocess, "Popen", track_start)
    monkeypatch.setattr(provider_operations, "bind_process", fail_binding)
    try:
        with pytest.raises(OSError, match="planning process binding cut"):
            _run(project)
        assert len(launched) == 1
        child, workspace = launched[0]
        assert child.returncode is not None
        assert workspace.exists()

        _, result = _run(project)
        assert result["detail"]["next_action"] == "operation_unknown", result
        assert len(launched) == 1
        store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
        try:
            events = [
                json.loads(row["payload"])
                for row in store.task_audit_events("provider.operation", "T-1")
            ]
            expected = [("intent", None)]
            if committed:
                expected.append(("process", None))
            expected.append(("terminal", "UNKNOWN"))
            assert [(row["event"], row.get("status")) for row in events] == expected
            execution = store.conn.execute(
                "SELECT status, pid, result FROM executions"
            ).fetchone()
            assert tuple(execution) == (
                "RUNNING", child.pid if committed else None, "cleanup_incomplete",
            )
        finally:
            store.close()
    finally:
        for child, workspace in launched:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            for stream in (child.stdin, child.stdout, child.stderr):
                stream.close()
            planning_execution._cleanup_review_workspace(workspace)


@pytest.mark.parametrize("artifact", ["plan", "challenge"])
def test_artifact_publication_cut_reuses_result_without_another_provider(
    tmp_path, monkeypatch, artifact
):
    from test_planning_execution import _script, _governed_config
    from test_run_ready import _project, _run
    from stagemesh import planning_execution
    from stagemesh.spec_planning import planning_artifact_paths, planning_challenge_path

    project = _project(tmp_path, ["T-1"], config=_governed_config(_script(tmp_path)))
    target = (
        planning_artifact_paths(project, "T-1")[0]
        if artifact == "plan"
        else planning_challenge_path(project, "T-1")
    )
    original = planning_execution._write_new

    def cut(path, text):
        if path == target:
            raise OSError("artifact publication cut")
        return original(path, text)

    monkeypatch.setattr(planning_execution, "_write_new", cut)
    try:
        _run(project)
    except OSError as exc:
        assert str(exc) == "artifact publication cut"
    assert not target.exists()
    monkeypatch.undo()
    _, result = _run(project)
    assert result["detail"]["next_action"] == "obtain_planning_approval", result
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        actors = [
            row[0] for row in store.conn.execute("SELECT actor FROM executions ORDER BY rowid")
        ]
        assert actors == ["planner", "challenger"]
        assert len(list(store.task_audit_events("planning.spec_produced", "T-1"))) == 1
        assert len(list(store.task_audit_events("planning.challenge_produced", "T-1"))) == 1
    finally:
        store.close()


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository", "foreign/repo"),
        ("contract_digest", "e" * 64),
        ("workload_digest", "f" * 64),
        ("approval_digest", "1" * 64),
    ],
)
def test_foreign_challenger_authority_cannot_authorize_revision(ledger, field, value):
    from stagemesh.spec_planning import freeze_planning_spec, freeze_planning_challenge

    planner = start(ledger)
    publish_planning_success(ledger, planner, payload())
    plan_hash = freeze_planning_spec(payload()).digest
    authority = replace(inputs("CHALLENGER"), plan_digest=plan_hash, **{field: value})
    challenge = {
        **payload("CHALLENGER"),
        "planning_spec_hash": plan_hash,
        "verdict": "revise",
        "findings": [{"kind": "missing-test", "summary": "Add meaningful coverage"}],
    }
    challenger = reserve_attempt(
        ledger, authority, claim_id=None, command=command_snapshot("challenger", ["challenger"])
    )
    publish_planning_success(ledger, challenger, challenge)
    revised = replace(
        inputs(),
        plan_digest=plan_hash,
        challenge_digest=freeze_planning_challenge(challenge).digest,
    )
    with pytest.raises(OperationRefusal, match="planning_revision_not_authorized"):
        reserve_attempt(
            ledger, revised, claim_id=None, command=command_snapshot("planner", ["planner"])
        )
    assert ledger.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2


def test_rehashed_terminal_candidate_cannot_substitute_planning_baseline(ledger):
    intent = start(ledger)
    publish_planning_success(ledger, intent, payload())
    row = ledger.conn.execute(
        "SELECT * FROM audit_events WHERE event_type='provider.operation' ORDER BY rowid DESC"
    ).fetchone()
    terminal = json.loads(row["payload"])
    assert terminal["event"] == "terminal"
    terminal["candidate_sha"] = "9" * 40
    terminal["digest"] = _digest({key: value for key, value in terminal.items() if key != "digest"})
    ledger.conn.execute(
        "UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(terminal), row["id"])
    )
    ledger.conn.execute(
        "UPDATE executions SET candidate_sha=? WHERE id=?", ("9" * 40, intent.execution_id)
    )
    ledger.conn.commit()
    with pytest.raises(OperationRefusal, match="planning_result_terminal_unproven"):
        completed_planning_result(ledger, inputs())


@pytest.mark.parametrize("mutation", ["delete", "command", "payload"])
def test_existing_files_do_not_bypass_operation_result_validation(tmp_path, mutation):
    from test_planning_execution import _script, _governed_config
    from test_run_ready import _project, _run

    project = _project(tmp_path, ["T-1"], config=_governed_config(_script(tmp_path)))
    _, initial = _run(project)
    assert initial["detail"]["next_action"] == "obtain_planning_approval"
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        if mutation == "delete":
            store.conn.execute("DELETE FROM audit_events WHERE event_type=?", (RESULT_EVENT,))
        else:
            event = RESULT_EVENT if mutation == "payload" else "planning.spec_produced"
            row = store.conn.execute(
                "SELECT * FROM audit_events WHERE event_type=? LIMIT 1", (event,)
            ).fetchone()
            value = json.loads(row["payload"])
            if mutation == "payload":
                value["payload"]["behavior"] = ["Substituted result"]
                value["result_digest"] = _digest(
                    {key: item for key, item in value.items() if key != "result_digest"}
                )
            else:
                value["command_digest"] = "0" * 64
            store.conn.execute(
                "UPDATE audit_events SET payload=? WHERE id=?", (json.dumps(value), row["id"])
            )
        store.conn.commit()
    finally:
        store.close()
    _, reopened = _run(project)
    assert reopened["detail"]["next_action"] == "planner_execution_unverified", reopened
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
    finally:
        store.close()


def test_window_replays_completed_challenge_without_provider_capacity(tmp_path, monkeypatch):
    from test_planning_execution import _script, _governed_config
    from test_run_ready import _project, _run
    from stagemesh import planning_execution
    from stagemesh.config import load_config
    from stagemesh.spec_planning import planning_challenge_path
    from stagemesh.run_window import run_window, WindowOptions, Check
    from stagemesh.survivor_wave import WaveHooks, RunResult, INTEGRATION_LOCAL
    from stagemesh.runtime_freshness import RuntimeFreshness
    from stagemesh.capacity import CapacityKind

    project = _project(tmp_path, ["T-1"], config=_governed_config(_script(tmp_path)))
    target = planning_challenge_path(project, "T-1")
    write = planning_execution._write_new

    def cut(path, text):
        if path == target:
            raise OSError("challenge publication cut")
        return write(path, text)

    monkeypatch.setattr(planning_execution, "_write_new", cut)
    with pytest.raises(OSError, match="challenge publication cut"):
        _run(project)
    monkeypatch.undo()
    monkeypatch.setattr(
        planning_execution.RuntimeCommandAdapter,
        "check_stage_capacity",
        lambda self, stage: CapacityKind.CAPACITY,
    )
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    config = load_config(project)
    baseline = store.task_baseline("T-1")
    pool = planning_execution.governed_planning_pool(config)
    before = store.conn.total_changes
    assert (
        planning_execution.governed_pickup_error(store, project, "T-1", config, pool, baseline)
        is None
    )
    assert not target.exists() and store.conn.total_changes == before

    def child(task, _steps):
        code, result = _run(project, "--task", task)
        return RunResult(result["stop_reason"], result["message"], code)

    try:
        report = run_window(
            store,
            project,
            config,
            WindowOptions(
                tasks=["T-1"], max_tasks=1, open_prs=False, integration_mode=INTEGRATION_LOCAL
            ),
            WaveHooks(
                child,
                lambda task: {},
                target_sha=lambda: baseline,
                is_ancestor=lambda old, new: True,
            ),
            base_ref="refs/heads/main",
            runtime=RuntimeFreshness(running_from="source"),
            list_prs=lambda project: [],
            provider_check=lambda store, config, strict_live: Check(
                "providers", True, "Synthetic implementation and review pool"
            ),
        )
        assert report.tasks, report
        assert report.tasks[0].stop_reason == "REFUSED:approval_missing", report
        assert target.exists()
        assert store.conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 2
    finally:
        store.close()


@pytest.mark.parametrize("role", ["PLANNER", "CHALLENGER", "ALL_HISTORY"])
def test_accountable_approval_cannot_hide_missing_operation_result(tmp_path, role):
    from test_planning_execution import _script, _governed_config
    from test_run_ready import _project, _run
    from stagemesh.config import load_config
    from stagemesh.spec_planning import (
        record_planning_approval,
        check_accountable_approval,
        BOUNDARY_PICKUP,
    )

    project = _project(tmp_path, ["T-1"], config=_governed_config(_script(tmp_path)))
    _run(project)
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        record_planning_approval(
            store,
            project,
            "T-1",
            authority=load_config(project).approval_authority,
            require_challenge=True,
        )
        assert check_accountable_approval(
            store, project, "T-1", BOUNDARY_PICKUP, record_refusal=False
        ).allowed
        rows = list(store.task_audit_events(RESULT_EVENT, "T-1"))
        victim = next(
            row
            for row in rows
            if json.loads(row["payload"])["artifact_kind"]
            == ("plan" if role == "PLANNER" else "challenge")
        )
        store.conn.execute("DELETE FROM audit_events WHERE id=?", (victim["id"],))
        if role == "ALL_HISTORY":
            store.conn.execute(
                "DELETE FROM audit_events WHERE event_type IN (?, ?)",
                (RESULT_EVENT, "provider.operation"),
            )
        store.conn.commit()
    finally:
        store.close()
    store = Store(project / ".stagemesh" / "stagemesh.sqlite3")
    try:
        assert not check_accountable_approval(
            store, project, "T-1", BOUNDARY_PICKUP, record_refusal=False
        ).allowed
    finally:
        store.close()
    _, result = _run(project)
    failed_role = "planner" if role == "ALL_HISTORY" else role.lower()
    assert result["detail"]["next_action"] == f"{failed_role}_execution_unverified", result
