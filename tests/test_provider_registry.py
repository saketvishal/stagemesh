from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import urllib.request
from argparse import Namespace
from pathlib import Path

import pytest
from test_provider_pool import TASK, Rig

import stagemesh.cli as cli_module
from stagemesh.config import ConfigValidationError, load_config
from stagemesh.domain import Stage
from stagemesh.provider_authorization import pinned_model
from stagemesh.provider_models import MAX_SNAPSHOT_BYTES, MAX_SNAPSHOT_MODELS
from stagemesh.provider_pool import IMPLEMENT, REVIEW
from stagemesh.providers import RuntimeCommandAdapter, adapters_from_config


def _config(tmp_path: Path, data: dict) -> Path:
    runtime = tmp_path / ".stagemesh"
    runtime.mkdir(exist_ok=True)
    (runtime / "config.json").write_text(json.dumps(data), encoding="utf-8")
    return tmp_path


@pytest.fixture
def read_provider_models(monkeypatch, capsys):
    def unexpected_effect(*_args, **_kwargs):
        pytest.fail("offline provider model inspection tried to spawn a process or access the network")

    monkeypatch.setattr(subprocess, "Popen", unexpected_effect)
    monkeypatch.setattr(urllib.request, "urlopen", unexpected_effect)

    def run(project: Path, provider: str, raw: bytes | None, *, interactive: bool = False) -> tuple[int, dict]:
        class Input(io.BytesIO):
            def isatty(self) -> bool:
                return interactive

            def read(self, size: int = -1) -> bytes:
                assert raw is not None, "configuration refusal must not read the snapshot"
                assert size == MAX_SNAPSHOT_BYTES + 1
                return super().read(size)

        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(Input(raw), encoding="utf-8"))
        code = cli_module.main(["--project", str(project), "provider", "models", "--provider", provider])
        output = capsys.readouterr()
        assert output.err == ""
        return code, json.loads(output.out)

    return run


def test_provider_models_inspects_snapshot_without_writes(tmp_path: Path, read_provider_models) -> None:
    project = _config(tmp_path, {
        "providers": {"agy": {"command": "agy", "review_command": "agy --model gemini-4-carbon-low"}},
        "authorization": {"unattended_providers": ["agy"]},
    })
    config_path = project / ".stagemesh" / "config.json"
    config_before = config_path.read_bytes()
    before = set(project.rglob("*"))

    code, payload = read_provider_models(project, "agy", (
        "gemini-4-carbon-low              Gemini 4 Carbon (Low)\r\n"
        "claude-sonnet-5-5\tPrivate Label Not For Display\r\n"
        "gemini-pro-orchestrator          Orchestration — metadata"
    ).encode())

    assert code == 0 and payload == {
        "status": "OPERATOR_SNAPSHOT_UNVERIFIED",
        "model_ids": ["gemini-4-carbon-low", "claude-sonnet-5-5", "gemini-pro-orchestrator"],
    }
    assert config_path.read_bytes() == config_before and set(project.rglob("*")) == before


def test_codex_provider_models_inspects_saved_single_response_without_writes(
    tmp_path: Path, read_provider_models,
) -> None:
    project = _config(tmp_path, {
        "providers": {"codex": {"command": "codex exec", "review_command": "codex exec --model gpt-example"}},
        "authorization": {"unattended_providers": ["codex"]},
    })
    config_path = project / ".stagemesh" / "config.json"
    config_before = config_path.read_bytes()
    before = set(project.rglob("*"))
    response = {
        "id": "saved-request",
        "result": {
            "data": [
                {"id": "option-id", "model": "gpt-example", "displayName": "Private label", "hidden": False},
                {"id": "hidden-id", "model": "gpt-example-hidden", "accountId": "private-account", "hidden": True},
            ],
            "nextCursor": None,
        },
    }

    assert read_provider_models(project, "codex", json.dumps(response).encode()) == (
        0, {"status": "OPERATOR_SNAPSHOT_UNVERIFIED", "model_ids": ["gpt-example", "gpt-example-hidden"]},
    )
    assert read_provider_models(project, "codex", b'{"id":1,"result":{"data":[],"nextCursor":null}}') == (
        0, {"status": "OPERATOR_SNAPSHOT_UNVERIFIED", "model_ids": []},
    )
    assert config_path.read_bytes() == config_before and set(project.rglob("*")) == before


@pytest.mark.parametrize("provider,config,status", [
    ("claude", {}, "UNSUPPORTED_PROVIDER"),
    ("codex", {}, "PROVIDER_NOT_CONFIGURED"),
    ("codex", {"providers": {"codex": "codex exec"}}, "PROVIDER_NOT_AUTHORIZED"),
    ("codex", {"providers": {"codex": "python wrapper.py"},
               "authorization": {"unattended_providers": ["codex"]}}, "PROVIDER_NOT_AUTHORIZED"),
    ("agy", {"providers": {}}, "PROVIDER_NOT_CONFIGURED"),
    ("agy", {"providers": {"agy": "agy"}}, "PROVIDER_NOT_AUTHORIZED"),
    ("agy", {"providers": {"agy": "agy", "codex": "codex exec"},
             "authorization": {"unattended_providers": ["codex"]}}, "PROVIDER_NOT_AUTHORIZED"),
    ("agy", {"providers": {"agy": "python wrapper.py"},
             "authorization": {"unattended_providers": ["agy"]}}, "PROVIDER_NOT_AUTHORIZED"),
    ("agy", {"providers": {"agy": {"command": "agy", "review_command": "python wrapper.py"}},
             "authorization": {"unattended_providers": ["agy"]}}, "PROVIDER_NOT_AUTHORIZED"),
    ("agy", {"providers": {"agy": "'"}, "authorization": {"unattended_providers": ["agy"]}},
     "CONFIGURATION_UNAVAILABLE"),
])
def test_provider_models_refuses_unavailable_or_unauthorized_configuration(
    tmp_path: Path, read_provider_models, provider: str, config: dict, status: str,
) -> None:
    project = _config(tmp_path, config)
    assert read_provider_models(project, provider, None) == (2, {"status": status, "model_ids": []})


@pytest.mark.parametrize("provider,command", [("agy", "agy"), ("codex", "codex exec")])
def test_provider_models_requires_piped_input_on_terminal(
    tmp_path: Path, read_provider_models, provider: str, command: str,
) -> None:
    project = _config(tmp_path, {
        "providers": {provider: command}, "authorization": {"unattended_providers": [provider]},
    })
    assert read_provider_models(project, provider, None, interactive=True) == (
        2, {"status": "SNAPSHOT_REQUIRED", "model_ids": []},
    )


@pytest.mark.parametrize("data,status", [
    (b"", "INVALID_SNAPSHOT"),
    (b"\xff", "INVALID_SNAPSHOT"),
    (b"gemini-low A label", "INVALID_SNAPSHOT"),
    (b"gemini-low    A label\ngemini-low    Conflicting label", "INVALID_SNAPSHOT"),
    (b"gemini-low    A label\nSign in to inspect your catalog", "INVALID_SNAPSHOT"),
    (b"gemini-low    A\x1b[0m label", "INVALID_SNAPSHOT"),
    (b"gemini-low    A\vclaude-low    Other", "INVALID_SNAPSHOT"),
    (b"vendor-sk-credential-like    A label", "INVALID_SNAPSHOT"),
    (b"private/identifier    A label", "INVALID_SNAPSHOT"),
    (b"a" * 129 + b"    A label", "INVALID_SNAPSHOT"),
    (b"a" * (MAX_SNAPSHOT_BYTES + 1), "SNAPSHOT_TOO_LARGE"),
    (b"\n".join(f"gemini-{index}    Label".encode() for index in range(MAX_SNAPSHOT_MODELS + 1)), "TOO_MANY_MODELS"),
])
def test_provider_models_withholds_invalid_or_unbounded_snapshots(
    tmp_path: Path, read_provider_models, data: bytes, status: str,
) -> None:
    project = _config(tmp_path, {"providers": {"agy": "agy"}, "authorization": {"unattended_providers": ["agy"]}})
    assert read_provider_models(project, "agy", data) == (2, {"status": status, "model_ids": []})


@pytest.mark.parametrize("data,status", [
    (b'{"id":1,"result":{"data":[{"model":"model-slug"}],"nextCursor":"private"}}', "INCOMPLETE_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[]}}', "INCOMPLETE_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[],"nextCursor":false}}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"error":{"message":"private server error"}}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"error":null,"result":{"data":[],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"id":true,"result":{"data":[],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"jsonrpc":"1.0","result":{"data":[],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"result":{"data":[],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"method":"model/list","id":1,"params":{},"result":{"data":[],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"result":{"data":{},"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[{"id":"option-id"}],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[{"model":9}],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[{"model":"private/identifier"}],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[{"model":"vendor-sk-secret"}],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[{"model":"test-model","default":NaN}],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[{"model":"a"},{"model":"a"}],"nextCursor":null}}', "AMBIGUOUS_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[],"nextCursor":"private","nextCursor":null}}', "AMBIGUOUS_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[{"model":"a","model":"b"}],"nextCursor":null}}', "AMBIGUOUS_SNAPSHOT"),
    (b'{"id":1,"result":{"data":[],"nextCursor":null}}\n{}', "INVALID_SNAPSHOT"),
    (b'{"id":1,"result":{"data":["\xff"],"nextCursor":null}}', "INVALID_SNAPSHOT"),
    (b"x" * (MAX_SNAPSHOT_BYTES + 1), "SNAPSHOT_TOO_LARGE"),
    (json.dumps({"id": 1, "result": {
        "data": [{"model": f"model-{i}"} for i in range(MAX_SNAPSHOT_MODELS + 1)], "nextCursor": None,
    }}).encode(), "TOO_MANY_MODELS"),
])
def test_codex_provider_models_refuses_unusable_responses(
    tmp_path: Path, read_provider_models, data: bytes, status: str,
) -> None:
    project = _config(tmp_path, {
        "providers": {"codex": "codex exec"}, "authorization": {"unattended_providers": ["codex"]},
    })
    assert read_provider_models(project, "codex", data) == (2, {"status": status, "model_ids": []})


def _picks(rig: Rig, stage: str, count: int, implementer: str | None = None) -> list[str]:
    """Simulate `count` consecutive selections the way the executor/reviewer do (announce, take first, record use)."""
    chosen = []
    for _ in range(count):
        verdicts = rig.pool.evaluate(rig.store, stage, TASK, implementer)
        ordered = rig.pool.announce(rig.store, stage, TASK, verdicts)
        chosen.append(ordered[0].name)
        rig.pool.record_use(rig.store, stage, TASK, ordered[0].name, "SUCCEEDED")
    return chosen


# --- config ------------------------------------------------------------------------------------


def test_object_form_providers_and_policy_are_parsed(tmp_path: Path) -> None:
    project = _config(
        tmp_path,
        {
            "providers": {
                "codex": "codex exec",  # legacy string form keeps working
                "my-agent": {"command": "my-agent run", "capabilities": ["IMPLEMENT"], "priority": 5, "weight": 3},
                "reviewer-bot": {"command": "reviewer-bot review", "capabilities": ["review"]},
            },
            "routing": {
                "pools": {"IMPLEMENT": ["codex", "my-agent"], "REVIEW": ["reviewer-bot"]},
                "provider_selection_policy": "weighted",
                "provider_weights": {"codex": 2},
            },
        },
    )
    config = load_config(project)
    assert config.provider_commands == {"codex": "codex exec", "my-agent": "my-agent run", "reviewer-bot": "reviewer-bot review"}
    assert config.provider_specs["my-agent"].capabilities == frozenset({"IMPLEMENT"})
    assert (config.provider_specs["my-agent"].priority, config.provider_specs["my-agent"].weight) == (5, 3)
    assert config.provider_specs["reviewer-bot"].capabilities == frozenset({"REVIEW"})  # legacy lowercase accepted
    assert "codex" not in config.provider_specs
    assert config.provider_selection_policy == "weighted" and config.provider_weights == {"codex": 2}


def test_explicit_registry_carries_declared_capabilities_without_injecting_catalog_providers(tmp_path: Path) -> None:
    project = _config(
        tmp_path,
        {"providers": {"my-agent": {"command": "my-agent run", "capabilities": ["IMPLEMENT"]}, "reviewer-bot": {"command": "rb review", "capabilities": ["REVIEW"]}}},
    )
    adapters = {a.name: a for a in adapters_from_config(load_config(project))}
    assert set(adapters) == {"my-agent", "reviewer-bot"}
    assert "code" in adapters["my-agent"].capabilities and "review" not in adapters["my-agent"].capabilities
    assert "review" in adapters["reviewer-bot"].capabilities and "code" not in adapters["reviewer-bot"].capabilities
    assert adapters["my-agent"].command == ("my-agent", "run")


def test_operator_model_ids_are_bounded_project_input_not_runtime_pins(tmp_path: Path) -> None:
    project = _config(tmp_path, {
        "providers": {
            "custom": {"command": "custom run", "operator_models": ["publisher/model-1", "model_2"]},
        },
    })
    config = load_config(project)
    assert config.provider_specs["custom"].operator_models == ("publisher/model-1", "model_2")
    assert adapters_from_config(config)[0].command == ("custom", "run")


@pytest.mark.parametrize(
    "data",
    [
        {"providers": {"x": {"command": "x", "capabilities": ["VALIDATE"]}}},
        {"providers": {"x": {"command": "x", "capabilities": []}}},
        {"providers": {"x": {"command": "x", "bogus": 1}}},
        {"providers": {"x": {"capabilities": ["IMPLEMENT"]}}},
        {"providers": {"x": {"command": "x", "weight": 0}}},
        {"providers": {"x": {"command": "x", "priority": -1}}},
        {"providers": {"x": {"command": "x", "weight": True}}},
        {"providers": {"has space": "x"}},
        {"providers": {"x": {"command": "x", "operator_models": "model-1"}}},
        {"providers": {"x": {"command": "x", "operator_models": ["model-1", "MODEL-1"]}}},
        {"providers": {"x": {"command": "x", "operator_models": ["model-1"] * 33}}},
        {"providers": {"x": {"command": "x", "operator_models": ["x" * 129]}}},
        {"providers": {"x": {"command": "x", "operator_models": ["model --api-key=secret"]}}},
        {"providers": {"x": {"command": "x", "operator_models": [7]}}},
        {"routing": {"provider_selection_policy": "random"}},
        {"routing": {"provider_profile": "project-x"}},
        {"routing": {"pools": {"IMPLEMENT": ["nope"]}}},
        {"routing": {"provider_weights": {"nope": 2}}},
        {"routing": {"provider_weights": {"codex": 0}}},
    ],
)
def test_invalid_provider_and_policy_config_is_rejected(tmp_path: Path, data: dict) -> None:
    with pytest.raises(ConfigValidationError):
        load_config(_config(tmp_path, data))


def test_env_command_overrides_work_for_builtins_and_custom_providers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _config(
        tmp_path,
        {"providers": {"codex": {"command": "codex exec"}, "my-agent": {"command": "my-agent run"}}},
    )
    monkeypatch.setenv("STAGEMESH_CODEX_CMD", "codex --override")
    monkeypatch.setenv("STAGEMESH_MY_AGENT_CMD", "other-agent go")
    commands = load_config(project).provider_commands
    assert commands["codex"] == "codex --override" and commands["my-agent"] == "other-agent go"


def test_default_policy_is_round_robin_and_stage_routes_still_load(tmp_path: Path) -> None:
    config = load_config(_config(tmp_path, {"routing": {"stage_routes": {"IMPLEMENT": "codex", "REVIEW": "claude"}}}))
    assert config.provider_selection_policy == "round_robin" and config.stage_routes == {"IMPLEMENT": "codex", "REVIEW": "claude"}



def test_balanced_provider_profile_sets_generic_stage_pools(tmp_path: Path) -> None:
    config = load_config(_config(tmp_path, {"routing": {"provider_profile": "balanced"}}))
    assert config.provider_profile == "balanced"
    assert config.provider_selection_policy == "least_recently_used"
    assert config.provider_pools[IMPLEMENT] == ("codex", "grok", "claude", "agy")
    assert config.provider_pools[REVIEW] == ("claude", "grok", "agy", "codex")


def test_provider_profile_use_balanced_writes_generic_config(tmp_path: Path) -> None:
    code = cli_module.main(["--project", str(tmp_path), "provider-profile", "use", "balanced", "--json"])

    assert code == 0
    config = load_config(tmp_path)
    assert config.provider_profile == "balanced"
    assert config.provider_pools[IMPLEMENT] == ("codex", "grok", "claude", "agy")
    assert config.provider_selection_policy == "least_recently_used"


def test_capacity_reports_balanced_policy_pools_and_skip_reasons(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _config(tmp_path, {"routing": {"provider_profile": "balanced"}})

    code = cli_module.main(["--project", str(tmp_path), "capacity", "--json"])

    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["active_provider_profile"] == "balanced"
    assert data["selection_policy"] == "least_recently_used"
    assert data["recent_use"] == {IMPLEMENT: [], REVIEW: []}
    assert data["provider_cooldowns"] == []
    assert data["stages"][IMPLEMENT]["pool"] == ["codex", "grok", "claude", "agy"]
    assert data["stages"][REVIEW]["pool"] == ["claude", "grok", "agy", "codex"]
    assert all("reason" in verdict for verdict in data["stages"][IMPLEMENT]["verdicts"])
    assert all("recent_use" in provider for provider in data["providers"])


def test_capacity_text_shows_policy_pools_and_each_provider_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _config(
        tmp_path,
        {
            "routing": {"provider_profile": "balanced"},
            "providers": {"claude": {"command": "claude -p", "max_concurrency": 3}},
        },
    )

    code = cli_module.main(["--project", str(tmp_path), "capacity"])

    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if line.startswith("active provider profile:")] == ["active provider profile: balanced"]
    assert [line for line in lines if line.startswith("selection policy:")] == ["selection policy: least_recently_used"]
    assert [line for line in lines if line.strip().startswith("pool:")] == [
        "  pool: claude",
        "  pool: claude",
    ]
    assert len([line for line in lines if line.strip().startswith("most recent use:")]) == 2
    assert len([line for line in lines if line.startswith("provider claude ")]) == 1
    assert not any(line.startswith("provider codex ") for line in lines)
    claude_line = next(line for line in lines if line.startswith("provider claude "))
    assert "max concurrency 3" in claude_line and "live check" in claude_line and "command " in claude_line
    assert not any(line.startswith("chosen:") for line in lines)


def test_capacity_legacy_chosen_line_is_labelled_as_fallback_check(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    _config(tmp_path, {"routing": {"provider_profile": "balanced"}})

    code = cli_module.main(
        [
            "--project",
            str(tmp_path),
            "capacity",
            "--primary",
            "codex",
            "--secondary",
            "claude",
            "--primary-down",
        ]
    )

    assert code == 0
    out = capsys.readouterr().out
    assert out.startswith("chosen: claude (legacy --primary/--secondary fallback check only")

def test_legacy_builtin_priority_config_is_normalized_to_round_robin(tmp_path: Path) -> None:
    project = _config(
        tmp_path,
        {
            "providers": {
                "codex": {
                    "command": "codex exec --model default-model",
                    "capabilities": ["IMPLEMENT", "REVIEW"],
                    "priority": 10,
                    "weight": 2,
                    "max_concurrency": 1,
                    "implement_command": "codex exec --model implementation-model",
                    "review_command": "codex exec --model review-model",
                    "recovery_setup_actions": {"missing_dependency": "python -m pip check"},
                    "operator_models": ["implementation-model", "review-model"],
                },
                "claude": {"command": "claude -p", "capabilities": ["IMPLEMENT", "REVIEW"], "priority": 20},
                "grok": {"command": "grok", "capabilities": ["IMPLEMENT", "REVIEW"], "priority": 30},
            },
            "routing": {
                "provider_selection_policy": "priority",
                "pools": {
                    "IMPLEMENT": ["codex", "claude", "grok"],
                    "REVIEW": ["claude", "grok", "codex"],
                },
            },
        },
    )

    config = load_config(project)

    assert config.provider_selection_policy == "round_robin"
    assert config.provider_pools[IMPLEMENT] == ("codex", "claude", "grok")
    assert config.provider_pools[REVIEW] == ("claude", "grok", "codex")
    assert all(spec.priority is None for spec in config.provider_specs.values())
    codex = config.provider_specs["codex"]
    assert (codex.weight, codex.max_concurrency) == (2, 1)
    assert codex.operator_models == ("implementation-model", "review-model")
    adapter = next(adapter for adapter in adapters_from_config(config) if adapter.name == "codex")
    assert pinned_model(adapter.command_for("code")) == "implementation-model"
    assert pinned_model(adapter.command_for("review")) == "review-model"
    assert adapter.recovery_setup_actions == (("missing_dependency", ("python", "-m", "pip", "check")),)

def test_config_json_shows_effective_default_providers_and_rotation_policy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _config(tmp_path, {})

    code = cli_module.main(["--project", str(project), "config", "--json"])

    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["routing"]["provider_selection_policy"] == "round_robin"
    assert data["routing"]["pools"][IMPLEMENT] == ["codex", "claude", "grok", "agy"]
    assert data["routing"]["pools"][REVIEW] == ["codex", "claude", "grok", "agy"]
    assert {"codex", "claude", "grok", "agy"} <= set(data["providers"])

def test_default_builtin_policy_rotates_across_all_four_providers(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"codex": "ok", "claude": "ok", "grok": "ok", "agy": "ok"})

    assert rig.pool.policy == "round_robin"
    assert _picks(rig, IMPLEMENT, 8) == ["codex", "claude", "grok", "agy", "codex", "claude", "grok", "agy"]
    assert _picks(rig, REVIEW, 6, implementer="codex") == ["claude", "grok", "agy", "claude", "grok", "agy"]
    text = rig.text()
    assert "selection policy: round_robin" in text
    assert "skipped codex: not_independent: uses the implementation command identity" in text

# --- custom providers, selection policies ----------------------------------------------------------


def test_custom_providers_implement_and_review_with_clear_logging(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"my-agent": "ok", "reviewer-bot": "ok"}, pools={IMPLEMENT: ("my-agent",), REVIEW: ("reviewer-bot",)})

    rig.tick(5)  # plan, implement, validate, review, integrate

    assert rig.stage == Stage.DONE
    candidate = rig.store.latest_candidate(TASK)
    assert candidate["produced_by"] == "my-agent"
    assert rig.review_payload()["review_provider"] == "reviewer-bot"
    text = rig.text()
    assert "provider registry:" in text and "my-agent (custom;" in text and "reviewer-bot (custom;" in text
    assert "selection policy: round_robin" in text
    assert "selected implementation provider my-agent (custom provider)" in text
    assert "selected review provider reviewer-bot (custom provider)" in text
    assert "final implementation provider: my-agent (custom provider)" in text


def test_catalog_providers_are_labelled_as_such(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"codex": "ok", "extra-agent": "ok"}, pools={IMPLEMENT: ("codex", "extra-agent"), REVIEW: ("extra-agent",)})
    rig.tick(2)
    assert "selected implementation provider codex (catalog provider)" in rig.text()
    assert "extra-agent (custom;" in rig.text() and "codex (catalog;" in rig.text()


def test_provider_without_the_stage_capability_is_skipped(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"reviewer-bot": "ok", "my-agent": "ok"}, pools={IMPLEMENT: ("reviewer-bot", "my-agent"), REVIEW: ("reviewer-bot",)})
    bot = rig.pool.adapters["reviewer-bot"]
    rig.pool.adapters["reviewer-bot"] = RuntimeCommandAdapter(bot.name, bot.command, frozenset({"review"}))
    verdicts = {v.provider: v for v in rig.pool.evaluate(rig.store, IMPLEMENT, TASK)}
    assert not verdicts["reviewer-bot"].eligible and verdicts["reviewer-bot"].reason.startswith("missing_capability")
    assert verdicts["my-agent"].eligible
    assert rig.pool.evaluate(rig.store, REVIEW, TASK)[0].eligible


def test_explicit_priority_policy_keeps_pool_order_unless_priorities_are_declared(tmp_path: Path) -> None:
    pools = {IMPLEMENT: ("alpha", "beta", "gamma"), REVIEW: ("alpha",)}
    rig = Rig(tmp_path / "a", {"alpha": "ok", "beta": "ok", "gamma": "ok"}, pools=pools, policy="priority")
    assert _picks(rig, IMPLEMENT, 3) == ["alpha", "alpha", "alpha"]
    ranked = Rig(tmp_path / "b", {"alpha": "ok", "beta": "ok", "gamma": "ok"}, pools=pools, policy="priority", priorities={"gamma": 1, "beta": 50})
    assert _picks(ranked, IMPLEMENT, 2) == ["gamma", "gamma"]
    assert [a.name for a in ranked.pool.order(ranked.store, IMPLEMENT, list(ranked.pool.adapters.values()))[0]] == ["gamma", "beta", "alpha"]


def test_round_robin_distributes_across_arbitrary_provider_names(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"alpha": "ok", "beta": "ok", "gamma": "ok"},
        pools={IMPLEMENT: ("alpha", "beta", "gamma"), REVIEW: ("alpha",)},
        policy="round_robin",
    )
    assert _picks(rig, IMPLEMENT, 7) == ["alpha", "beta", "gamma", "alpha", "beta", "gamma", "alpha"]
    assert "round_robin: previous IMPLEMENT provider was" in rig.text()


def test_round_robin_skips_ineligible_providers_in_the_rotation(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"alpha": "ok", "beta": None, "gamma": "ok"},
        pools={IMPLEMENT: ("alpha", "beta", "gamma"), REVIEW: ("alpha",)},
        policy="round_robin",
    )
    assert _picks(rig, IMPLEMENT, 4) == ["alpha", "gamma", "alpha", "gamma"]
    assert "skipped beta: cli_not_installed" in rig.text()


def test_least_recently_used_prefers_never_used_then_the_oldest_use(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"alpha": "ok", "beta": "ok", "gamma": "ok"},
        pools={IMPLEMENT: ("alpha", "beta", "gamma"), REVIEW: ("alpha",)},
        policy="least_recently_used",
    )
    rig.pool.record_use(rig.store, IMPLEMENT, TASK, "beta", "SUCCEEDED")
    rig.pool.record_use(rig.store, IMPLEMENT, TASK, "alpha", "SUCCEEDED")
    assert _picks(rig, IMPLEMENT, 4) == ["gamma", "beta", "alpha", "gamma"]  # gamma never used; then oldest first
    assert "least_recently_used: never used for this stage" in rig.text()
    rig.pool.record_use(rig.store, REVIEW, TASK, "gamma", "ANSWERED")  # other stages do not affect IMPLEMENT
    assert _picks(rig, IMPLEMENT, 1) == ["beta"]


def test_weighted_policy_follows_weights_deterministically(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"alpha": "ok", "beta": "ok", "gamma": "ok"},
        pools={IMPLEMENT: ("alpha", "beta", "gamma"), REVIEW: ("alpha",)},
        policy="weighted",
        weights={"alpha": 1, "beta": 2, "gamma": 1},
    )
    picks = _picks(rig, IMPLEMENT, 8)
    assert picks == ["beta", "alpha", "beta", "gamma", "beta", "alpha", "beta", "gamma"]
    assert {n: picks.count(n) for n in ("alpha", "beta", "gamma")} == {"alpha": 2, "beta": 4, "gamma": 2}
    assert "weighted: weight 2" in rig.text()


def test_review_never_selects_the_implementer_under_any_policy(tmp_path: Path) -> None:
    for policy in ("priority", "round_robin", "least_recently_used", "weighted"):
        rig = Rig(
            tmp_path / policy,
            {"alpha": "ok", "beta": "ok", "gamma": "ok", "delta": "ok"},
            pools={IMPLEMENT: ("alpha",), REVIEW: ("alpha", "beta", "gamma", "delta")},
            policy=policy,
            weights={"alpha": 9, "beta": 1, "gamma": 1, "delta": 1},
        )
        picks = _picks(rig, REVIEW, 9, implementer="alpha")
        assert "alpha" not in picks, policy
        if policy != "priority":
            assert {"beta", "gamma", "delta"} <= set(picks), policy
        assert "skipped alpha: not_independent: uses the implementation command identity" in rig.text()


def test_review_also_skips_providers_sharing_the_implementers_command(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"alpha": "ok", "beta": "ok", "gamma": "ok"}, pools={IMPLEMENT: ("alpha",), REVIEW: ("beta", "gamma")}, policy="round_robin")
    gamma = rig.pool.adapters["gamma"]
    rig.pool.adapters["beta"] = RuntimeCommandAdapter("beta", gamma.command)  # same runtime identity as gamma
    verdicts = {v.provider: v for v in rig.pool.evaluate(rig.store, REVIEW, TASK, "gamma")}
    assert verdicts["beta"].reason == "not_independent: uses the implementation command identity"
    assert verdicts["gamma"].reason == "not_independent: uses the implementation command identity"


# --- fallback / cooldown / pinning / single-agent ----------------------------------------------------


def test_fallback_follows_the_policy_order_when_the_selected_provider_fails(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"alpha": "ok", "beta": "auth-fail", "gamma": "ok"},
        pools={IMPLEMENT: ("alpha", "beta", "gamma"), REVIEW: ("alpha",)},
        policy="round_robin",
    )
    rig.pool.record_use(rig.store, IMPLEMENT, TASK, "alpha", "SUCCEEDED")  # next in rotation: beta

    rig.tick(2)  # plan, implement

    assert rig.store.latest_candidate(TASK)["produced_by"] == "gamma"
    text = rig.text()
    assert "selected implementation provider beta (custom provider): round_robin" in text
    assert "fallback: beta failed (authentication_failure) -> trying gamma" in text
    assert "fallback after the preferred provider failed" in text
    assert rig.pool.uses(rig.store, IMPLEMENT)[-1][0] == "gamma"  # rotation continues from the provider that answered


def test_cooldown_removes_a_provider_from_the_rotation(tmp_path: Path) -> None:
    rig = Rig(
        tmp_path,
        {"alpha": "ok", "beta": "ok", "gamma": "ok"},
        pools={IMPLEMENT: ("alpha", "beta", "gamma"), REVIEW: ("alpha",)},
        policy="round_robin",
    )
    rig.pool.record_failure(rig.store, IMPLEMENT, TASK, "beta", "quota_rate_limit")
    assert _picks(rig, IMPLEMENT, 4) == ["alpha", "gamma", "alpha", "gamma"]
    assert "skipped beta: provider_cooldown: quota_rate_limit" in rig.text()


def _wired(tmp_path: Path, config: dict, **args) -> tuple[Rig, object]:
    rig = Rig(tmp_path, {"alpha": "ok"})
    script = tmp_path / "provider.py"
    commands = {name: f'"{sys.executable}" "{script}" ok {name}' for name in ("alpha", "beta", "gamma")}
    providers = {name: {"command": cmd, "capabilities": ["IMPLEMENT", "REVIEW"]} for name, cmd in commands.items()}
    (rig.project / ".stagemesh" / "config.json").write_text(json.dumps({"providers": providers, **config}), encoding="utf-8")
    loaded = load_config(rig.project)
    coord, info = cli_module._build_coordinator(
        Namespace(dry_run=False, **args), rig.project, loaded, rig.store, None, rig.log
    )
    return rig, (coord, info)


def test_explicit_provider_flag_pins_implementation_to_that_provider(tmp_path: Path) -> None:
    _, (coord, info) = _wired(
        tmp_path,
        {"routing": {"pools": {"IMPLEMENT": ["alpha", "beta"], "REVIEW": ["beta", "gamma"]}, "provider_selection_policy": "round_robin"}},
        provider="beta",
    )
    assert coord.executor.pool.pool(IMPLEMENT) == ("beta",)
    assert coord.executor.pool.pool(REVIEW) == ("beta", "gamma") and info["selection_policy"] == "round_robin"


def test_cli_wiring_reports_the_policy_selected_provider(tmp_path: Path) -> None:
    _, (coord, info) = _wired(
        tmp_path,
        {
            "routing": {
                "pools": {"IMPLEMENT": ["alpha", "beta"], "REVIEW": ["gamma", "beta"]},
                "provider_selection_policy": "weighted",
                "provider_weights": {"beta": 2},
            }
        },
        provider=None,
    )
    assert coord.executor.pool.pool(IMPLEMENT) == ("alpha", "beta")
    assert info["provider"] == "beta"
    assert info["review_provider"] == "dynamic-pool:beta,gamma"


def test_supervised_coordinator_wires_explicit_github_hosted_ci_without_calling_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STAGEMESH_GITHUB_TOKEN", "test-token")
    _, (coord, _) = _wired(
        tmp_path,
        {
            "autonomy": {"enabled": True},
            "github": {"owner": "octo", "repo": "project", "token": "test-token"},
        },
        provider=None,
    )

    assert coord.guard is not None
    assert coord.guard.hosted_ci.owner == "octo"
    assert coord.guard.hosted_ci.repo == "project"
    assert coord.guard.hosted_ci.transport.token == "test-token"


def test_supervised_coordinator_does_not_enable_hosted_ci_without_explicit_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("STAGEMESH_GITHUB_TOKEN", raising=False)
    _, (coord, _) = _wired(
        tmp_path,
        {
            "autonomy": {"enabled": True},
            "github": {"owner": "octo", "repo": "project"},
        },
        provider=None,
    )

    assert coord.guard is not None
    assert coord.guard.hosted_ci is None


def test_cli_review_setup_ignores_implementation_provider_backoff(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"alpha": "ok", "beta": "ok", "gamma": "ok"})
    for provider in ("alpha", "beta", "gamma"):
        rig.pool.record_failure(rig.store, IMPLEMENT, TASK, provider, "provider_timeout")
    rig.store.add_candidate(TASK, "abc123", "gamma", durable_handoff=True)
    rig.store.advance_task(TASK, Stage.REVIEW)
    commands = {
        name: f'"{sys.executable}" "{tmp_path / "provider.py"}" ok {name}'
        for name in ("alpha", "beta", "gamma")
    }
    providers = {name: {"command": cmd, "capabilities": ["IMPLEMENT", "REVIEW"]} for name, cmd in commands.items()}
    (rig.project / ".stagemesh" / "config.json").write_text(
        json.dumps({"providers": providers, "routing": {"pools": {"IMPLEMENT": ["alpha", "beta", "gamma"], "REVIEW": ["alpha", "beta", "gamma"]}}}),
        encoding="utf-8",
    )

    _, info = cli_module._build_coordinator(
        Namespace(dry_run=False, provider=None),
        rig.project,
        load_config(rig.project),
        rig.store,
        cli_module.TargetSelection(TASK),
        rig.log,
    )

    assert info["provider"] == "deferred"
    assert info["review_provider"].startswith("dynamic-pool:")
    assert "gamma" not in info["review_provider"]
    assert len(info["implementation_skipped"]) == 3


def test_capacity_command_reports_stage_verdicts_and_local_cooldown(tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"alpha": "ok", "beta": "ok", "gamma": "ok"})
    rig.pool.record_failure(rig.store, IMPLEMENT, TASK, "beta", "quota_rate_limit")
    commands = {
        name: f'"{sys.executable}" "{tmp_path / "provider.py"}" ok {name}'
        for name in ("alpha", "beta", "gamma")
    }
    providers = {name: {"command": cmd, "capabilities": ["IMPLEMENT", "REVIEW"]} for name, cmd in commands.items()}
    (rig.project / ".stagemesh" / "config.json").write_text(
        json.dumps({"providers": providers, "routing": {"pools": {"IMPLEMENT": ["beta", "alpha"], "REVIEW": ["beta", "gamma"]}}}),
        encoding="utf-8",
    )

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli_module.main(["--project", str(rig.project), "capacity", "--task", TASK, "--json"])
    data = json.loads(out.getvalue())

    assert code == 0
    impl = {v["provider"]: v for v in data["stages"]["IMPLEMENT"]["verdicts"]}
    review = {v["provider"]: v for v in data["stages"]["REVIEW"]["verdicts"]}
    assert impl["beta"]["reason"].startswith("provider_cooldown: quota_rate_limit")
    assert review["beta"]["eligible"] is True
    assert data["providers"][0]["live_acceptance"] == "not_run"


def test_single_agent_mode_stays_single_provider_under_any_policy(tmp_path: Path) -> None:
    _, (coord, info) = _wired(
        tmp_path,
        {"routing": {"mode": "SINGLE_AGENT", "single_agent_provider": "beta", "require_independent_review": False, "provider_selection_policy": "round_robin"}},
        provider=None,
    )
    pool = coord.executor.pool
    assert pool.pool(IMPLEMENT) == ("beta",) and pool.pool(REVIEW) == ("beta",)
    assert info["review_provider"] == "single-agent-deterministic-fallback"


def test_stage_routes_are_a_preference_and_priorities_shape_the_default_pool(tmp_path: Path) -> None:
    _, (coord, _) = _wired(
        tmp_path,
        {"routing": {"stage_routes": {"IMPLEMENT": "gamma"}}},
        provider=None,
    )
    pool = coord.executor.pool
    assert pool.pool(IMPLEMENT)[0] == "gamma"  # routed provider first, everything else is fallback
    assert {"alpha", "beta"} <= set(pool.pool(IMPLEMENT))
