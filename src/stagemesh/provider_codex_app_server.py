"""Protocol validation for the governed Codex stdio startup handshake."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .execution import ProviderExchange, ProviderOwnerBoundary


_MAX_MESSAGE = 256 * 1024
_STARTUP_FIELDS = frozenset({"home", "config_sha256", "account_reference", "model", "profile"})


class CodexIdentityUnavailable(RuntimeError):
    """A bounded handshake could not prove the authenticated Codex actor."""


@dataclass(frozen=True, repr=False)
class CodexStartup:
    home: Path
    config_sha256: str
    account_reference: str
    model: str
    profile: str

    @classmethod
    def from_readiness(cls, data: object, *, project: Path, workspace: Path) -> CodexStartup:
        if not isinstance(data, dict) or data.keys() != _STARTUP_FIELDS:
            raise CodexIdentityUnavailable("codex_startup_evidence_missing")
        if any(not isinstance(value, str) or not value or value.strip() != value for value in data.values()):
            raise CodexIdentityUnavailable("codex_startup_evidence_invalid")
        for name in ("config_sha256", "account_reference"):
            if len(data[name]) != 64 or any(part not in "0123456789abcdef" for part in data[name]):
                raise CodexIdentityUnavailable("codex_startup_evidence_invalid")
        home = Path(data["home"])
        personal = [Path.home() / ".codex"]
        if original_home := os.environ.get("CODEX_HOME"):
            personal.append(Path(original_home))
        try:
            if (not home.is_absolute() or home != home.resolve(strict=True) or not home.is_dir()
                    or any(home.is_relative_to(path.resolve()) or path.resolve().is_relative_to(home)
                           for path in (project, workspace, *personal))):
                raise CodexIdentityUnavailable("codex_startup_home_unverified")
        except (OSError, RuntimeError, ValueError) as exc:
            if isinstance(exc, CodexIdentityUnavailable):
                raise
            raise CodexIdentityUnavailable("codex_startup_home_unverified") from None
        startup = cls(home, data["config_sha256"], data["account_reference"], data["model"], data["profile"])
        startup.check_config()
        return startup

    def check_config(self) -> None:
        path = self.home / "config.toml"
        try:
            if path.resolve(strict=True) != path:
                raise CodexIdentityUnavailable("codex_startup_config_changed")
            with path.open("rb") as stream:
                data = stream.read(64 * 1024 + 1)
            if len(data) > 64 * 1024 or hashlib.sha256(data).hexdigest() != self.config_sha256:
                raise CodexIdentityUnavailable("codex_startup_config_changed")
            config = tomllib.loads(data.decode("utf-8"))
        except (OSError, ValueError):
            raise CodexIdentityUnavailable("codex_startup_config_changed") from None
        expected = {
            "model": self.model,
            "model_provider": "openai",
            "default_permissions": self.profile,
            "windows": {"sandbox": "mxc"},
            "analytics": {"enabled": False},
            "permissions": {self.profile: {
                "filesystem": {":minimal": "read", str(self.home): "deny", ":workspace_roots": {".": "write"}},
                "network": {"enabled": False},
            }},
        }
        if config != expected or self.profile.startswith(":"):
            raise CodexIdentityUnavailable("codex_startup_config_unapproved")

    def environment(self) -> dict[str, str]:
        allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP",
                   "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "HOMEDRIVE", "HOMEPATH"}
        values = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        return {**values, "CODEX_HOME": str(self.home), "CODEX_SQLITE_HOME": str(self.home)}


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate JSON field")
        fields[key] = value
    return fields


def _message(line: str) -> dict[str, object]:
    if len(line) > _MAX_MESSAGE:
        raise CodexIdentityUnavailable("codex_identity_oversized_reply")
    try:
        message = json.loads(line, object_pairs_hook=_unique_fields)
    except ValueError as exc:
        raise CodexIdentityUnavailable("codex_identity_invalid_reply") from exc
    if not isinstance(message, dict):
        raise CodexIdentityUnavailable("codex_identity_invalid_reply")
    return message


def startup_reply(
    lines: Iterable[str], request_id: int, *, observe: Callable[[dict[str, object]], None] | None = None,
) -> dict[str, object]:
    """Read a correlated reply from a bounded, timeout-controlled stdout reader."""
    for line in lines:
        message = _message(line)
        if "method" in message:
            # The startup exchange can receive status notifications. The server
            # has no authority to request tools, credentials or approvals here.
            if "id" in message or not isinstance(message["method"], str):
                raise CodexIdentityUnavailable("codex_identity_unexpected_request")
            if observe is not None:
                observe(message)
            continue
        if type(message.get("id")) is not int or message["id"] != request_id:
            raise CodexIdentityUnavailable("codex_identity_uncorrelated_reply")
        result = message.get("result")
        if "error" in message or not isinstance(result, dict):
            raise CodexIdentityUnavailable("codex_identity_unavailable")
        return result
    raise CodexIdentityUnavailable("codex_identity_missing_reply")


def chatgpt_actor(account_reply: dict[str, object]) -> str:
    """Extract the private actor ID. The caller must also verify backend and workspace."""
    account = account_reply.get("account")
    actor = account_reply.get("userId")
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        raise CodexIdentityUnavailable("codex_identity_subscription_required")
    if account_reply.get("requiresOpenaiAuth") is not True:
        raise CodexIdentityUnavailable("codex_identity_subscription_required")
    if not isinstance(actor, str) or not 0 < len(actor) <= 512 or not actor.isascii() or not actor.isprintable():
        raise CodexIdentityUnavailable("codex_identity_actor_missing")
    if any(character.isspace() for character in actor):
        raise CodexIdentityUnavailable("codex_identity_actor_missing")
    return actor


@dataclass(frozen=True, repr=False)
class CodexSubscriptionIdentity:
    actor: str
    account: str


def _subscription_identity(reply: dict[str, object]) -> CodexSubscriptionIdentity:
    actor = chatgpt_actor(reply)
    routing = reply.get("workspaceRouting")
    if (not isinstance(routing, dict) or routing.get("backendOrigin") != "https://chatgpt.com"
            or routing.get("accountRoutingOverride") != "NO_CONSTRAINT"):
        raise CodexIdentityUnavailable("codex_task_route_unverified")
    account = routing.get("chatgptAccountId")
    if (not isinstance(account, str) or not 0 < len(account) <= 512 or not account.isascii()
            or not account.isprintable() or any(character.isspace() for character in account)):
        raise CodexIdentityUnavailable("codex_task_account_unverified")
    return CodexSubscriptionIdentity(actor, account)


def _read_startup_account(send: Callable[[dict[str, object]], None], replies: Iterable[str]) -> dict[str, object]:
    messages = iter(replies)
    send({"id": 1, "method": "initialize", "params": {
        "clientInfo": {"name": "stagemesh", "version": "1"},
        "capabilities": {"experimentalApi": True},
    }})
    startup_reply(messages, 1)
    send({"method": "initialized"})
    send({"id": 2, "method": "account/read", "params": {"refreshToken": False}})
    return startup_reply(messages, 2)


def read_startup_actor(send: Callable[[dict[str, object]], None], replies: Iterable[str]) -> str:
    """Probe actor metadata over the owned stdio transport without creating a thread."""
    return chatgpt_actor(_read_startup_account(send, replies))


def _turn_completion(messages: Iterable[str], early: list[dict[str, object]], thread_id: str, turn_id: str) -> str:
    from itertools import chain

    for message in chain(early, map(_message, messages)):
        if "id" in message or not isinstance(message.get("method"), str):
            raise CodexIdentityUnavailable("codex_task_unexpected_protocol_message")
        if message["method"] in {"account/updated", "thread/closed"}:
            raise CodexIdentityUnavailable("codex_task_identity_changed")
        if message["method"] != "turn/completed":
            continue
        params = message.get("params")
        if not isinstance(params, dict) or params.get("threadId") != thread_id:
            raise CodexIdentityUnavailable("codex_task_turn_mismatch")
        turn = params.get("turn")
        if not isinstance(turn, dict) or turn.get("id") != turn_id or turn.get("status") != "completed" or turn.get("error"):
            raise CodexIdentityUnavailable("codex_task_turn_unverified")
        items = turn.get("items")
        if not isinstance(items, list):
            raise CodexIdentityUnavailable("codex_task_turn_unverified")
        output = [item["text"] for item in items if isinstance(item, dict) and item.get("type") == "agentMessage"
                  and isinstance(item.get("text"), str)]
        return "\n".join(output)
    raise CodexIdentityUnavailable("codex_task_turn_missing")


def _thread_id(reply: dict[str, object], *, model: str, workspace: Path, permission_profile: str) -> str:
    thread, cwd = reply.get("thread"), reply.get("cwd")
    sandbox = reply.get("sandbox")
    active_profile = reply.get("activePermissionProfile")
    if not isinstance(active_profile, dict) or active_profile.get("id") != permission_profile:
        raise CodexIdentityUnavailable("codex_task_permission_profile_changed")
    if (reply.get("modelProvider") != "openai" or reply.get("model") != model
            or reply.get("approvalPolicy") != "never" or not isinstance(sandbox, dict)
            or sandbox.get("type") != "workspaceWrite" or sandbox.get("networkAccess") is not False):
        raise CodexIdentityUnavailable("codex_task_thread_policy_changed")
    if not isinstance(cwd, str) or Path(cwd).resolve() != workspace.resolve():
        raise CodexIdentityUnavailable("codex_task_workspace_changed")
    thread_id = thread.get("id") if isinstance(thread, dict) else None
    if not isinstance(thread_id, str) or not thread_id:
        raise CodexIdentityUnavailable("codex_task_thread_unverified")
    return thread_id


def run_governed_codex_turn(
    send: Callable[[dict[str, object]], None], replies: Iterable[str], *, workspace: Path, prompt: str,
    model: str, permission_profile: str, authorize: Callable[[CodexSubscriptionIdentity], None],
    check_turn: Callable[[], None],
) -> str:
    """Run one owned turn. The launch owner supplies effective route and sandbox authority."""
    if not permission_profile or permission_profile.startswith(":") or permission_profile.strip() != permission_profile:
        raise CodexIdentityUnavailable("codex_task_named_permission_profile_required")
    messages = iter(replies)
    identity = _subscription_identity(_read_startup_account(send, messages))
    send({"id": 3, "method": "config/read", "params": {"includeLayers": False}})
    def reject_identity_change(notification: dict[str, object]) -> None:
        if notification.get("method") in {"account/updated", "thread/closed"}:
            raise CodexIdentityUnavailable("codex_task_identity_changed")

    config = startup_reply(messages, 3, observe=reject_identity_change).get("config")
    if (not isinstance(config, dict) or config.get("model_provider") not in (None, "openai")
            or config.get("model") != model or config.get("model_providers") not in (None, {})
            or config.get("openai_base_url") is not None
            or config.get("chatgpt_base_url") not in (None, "https://chatgpt.com/backend-api/", "https://chatgpt.com/backend-api")):
        raise CodexIdentityUnavailable("codex_task_route_unverified")
    authorize(identity)
    check_turn()
    send({"id": 4, "method": "thread/start", "params": {"cwd": str(workspace), "model": model,
          "modelProvider": "openai", "approvalPolicy": "never", "permissions": permission_profile,
          "allowProviderModelFallback": False, "ephemeral": True}})
    thread_id = _thread_id(startup_reply(messages, 4, observe=reject_identity_change), model=model, workspace=workspace,
                          permission_profile=permission_profile)
    send({"id": 5, "method": "account/read", "params": {"refreshToken": False}})
    if _subscription_identity(startup_reply(messages, 5, observe=reject_identity_change)) != identity:
        raise CodexIdentityUnavailable("codex_task_identity_changed")
    check_turn()
    early: list[dict[str, object]] = []

    def observe(notification: dict[str, object]) -> None:
        if notification.get("method") in {"turn/completed", "account/updated", "thread/closed"}:
            if len(early) >= 4:
                raise CodexIdentityUnavailable("codex_task_turn_ambiguous")
            early.append(notification)

    send({"id": 6, "method": "turn/start", "params": {"threadId": thread_id, "input": [{"type": "text", "text": prompt}]}})
    turn = startup_reply(messages, 6, observe=observe).get("turn")
    if not isinstance(turn, dict) or not isinstance(turn.get("id"), str) or not turn["id"]:
        raise CodexIdentityUnavailable("codex_task_turn_unverified")
    output = _turn_completion(messages, early, thread_id, turn["id"])
    send({"id": 7, "method": "account/read", "params": {"refreshToken": False}})
    if _subscription_identity(startup_reply(messages, 7, observe=reject_identity_change)) != identity:
        raise CodexIdentityUnavailable("codex_task_identity_changed")
    check_turn()
    return output


def owned_codex_exchange(
    *, workspace: Path, model: str, permission_profile: str,
    authorize: Callable[[CodexSubscriptionIdentity], None], check_turn: Callable[[], None],
) -> ProviderExchange:
    """Bind the Codex exchange to an already-owned child and owner-thread checks."""
    from .execution import ProviderProtocolRefusal
    from .provider_operations import OperationRefusal

    def exchange(proc: subprocess.Popen[str], prompt: str, owner: ProviderOwnerBoundary) -> tuple[str, str]:
        def send(frame: dict[str, object]) -> None:
            owner.require_turn_writable()
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(frame, separators=(",", ":")) + "\n")
            proc.stdin.flush()

        def replies() -> Iterable[str]:
            assert proc.stdout is not None
            while line := proc.stdout.readline(_MAX_MESSAGE + 1):
                if len(line) > _MAX_MESSAGE:
                    raise CodexIdentityUnavailable("codex_identity_oversized_reply")
                yield line

        try:
            if proc.stdin is None or proc.stdout is None or proc.stderr is not None:
                raise ProviderProtocolRefusal("codex_task_invalid_transport")
            output = run_governed_codex_turn(
                send, replies(), workspace=workspace, prompt=prompt, model=model,
                permission_profile=permission_profile,
                authorize=lambda identity: owner.on_owner_thread(lambda: authorize(identity)),
                check_turn=lambda: owner.on_owner_thread(check_turn),
            )
        except CodexIdentityUnavailable as exc:
            raise ProviderProtocolRefusal(str(exc)) from None
        except OperationRefusal as exc:
            raise ProviderProtocolRefusal(exc.code) from None
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            if proc.stdout is not None:
                proc.stdout.close()
            proc.wait()
        return output, ""

    return exchange
