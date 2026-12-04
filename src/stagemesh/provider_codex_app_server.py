"""One authorized stdio turn on an already owned Codex app-server child."""

from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import stat
import subprocess
import threading
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TypeVar


_MAX_FRAME_BYTES = 2 * 1024 * 1024
_QueueValue = TypeVar("_QueueValue")
_MAX_TURN_ITEMS = 4096
_STDIO_COMMANDS = (("app-server",), ("app-server", "--listen", "stdio://"))
_IGNORABLE_NOTICES = frozenset({"account/rateLimits/updated"})
_THREAD_NOTICES = frozenset(
    {"thread/started", "thread/status/changed", "thread/tokenUsage/updated"}
)
_TURN_NOTICES = frozenset(
    {"turn/started", "turn/plan/updated", "turn/diff/updated", "item/started"}
)
_WORKLOAD_EVENTS = _THREAD_NOTICES | _TURN_NOTICES | {"turn/completed", "item/completed"}
_CHATGPT_ORIGIN = "https://chatgpt.com"
_CHATGPT_ENDPOINTS = (None, f"{_CHATGPT_ORIGIN}/backend-api", f"{_CHATGPT_ORIGIN}/backend-api/")
_MAX_CONFIG_BYTES = 64 * 1024
_INHERITED_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
    }
)
_ISOLATED_ENV = (
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "TMPDIR",
    "TEMP",
    "TMP",
)
_CONFIG_KEYS = frozenset(
    {
        "model",
        "model_provider",
        "forced_login_method",
        "cli_auth_credentials_store",
        "web_search",
        "approval_policy",
        "default_permissions",
        "permissions",
        "model_reasoning_effort",
        "model_reasoning_summary",
        "model_verbosity",
        "chatgpt_base_url",
        "service_tier",
    }
)
_AMBIENT_CONFIG = (
    "AGENTS.md",
    "AGENTS.override.md",
    ".git",
    ".codex",
)
_HOME_INSTRUCTIONS = (
    "AGENTS.md",
    "AGENTS.override.md",
    "hooks.json",
    "hooks",
    "rules",
    "skills",
    "plugins",
)


class CodexProtocolError(RuntimeError):
    """Unverified exchange. Messages omit provider output, identities and paths."""


@dataclass(frozen=True)
class CodexStageRoute:
    """Exact values from the current stage authority and host qualification."""

    actor_id: str = field(repr=False)
    account_id: str = field(repr=False)
    backend_origin: str
    account_routing_override: str
    model: str
    permission_profile: str
    sandbox: str


@dataclass(frozen=True)
class CodexIdentity:
    actor_id: str = field(repr=False)
    account_id: str = field(repr=False)
    backend_origin: str
    account_routing_override: str
    model: str
    provider: str = "openai"
    publisher: str = "openai"


@dataclass(frozen=True)
class CodexTurnResult:
    thread_id: str = field(repr=False)
    turn_id: str = field(repr=False)
    item_id: str = field(repr=False)
    text: str = field(repr=False)


@dataclass(frozen=True)
class CodexHomeIdentity:
    """Local filesystem identity to recheck along with the operator's host proof."""

    path: Path = field(repr=False)
    device: int
    inode: int
    config_sha256: str


def is_codex_app_server_command(command: Sequence[str]) -> bool:
    """Match only the direct, override-free Codex stdio entry point."""
    return bool(
        command
        and isinstance(command[0], str)
        and Path(command[0]).name.casefold() in {"codex", "codex.exe"}
        and tuple(command[1:]) in _STDIO_COMMANDS
    )


def _real_directory(path: Path) -> bool:
    return path.is_absolute() and path.resolve(strict=True) == path and path.is_dir()


def _read_dedicated_config(path: Path) -> bytes:
    if path.resolve(strict=True) != path:
        raise CodexProtocolError("Codex app-server dedicated settings resolve elsewhere")
    options = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    with os.fdopen(os.open(path, options), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CodexProtocolError("Codex app-server dedicated settings are not a file")
        return stream.read(_MAX_CONFIG_BYTES + 1)


def _check_dedicated_config(config: dict[str, object], route: CodexStageRoute) -> None:
    profiles = _object(config.get("permissions"))
    configured_profile = _object(profiles.get(route.permission_profile))
    network = _object(configured_profile.get("network"))
    if (
        config.keys() - _CONFIG_KEYS
        or config.get("default_permissions") not in (None, route.permission_profile)
        or not isinstance(configured_profile.get("filesystem"), dict)
        or network.get("enabled") is not False
    ):
        raise CodexProtocolError("Codex app-server dedicated settings are outside the allowlist")
    _check_route_configuration(config, route)


def codex_app_server_home_identity(
    home: Path,
    config_sha256: str,
    route: CodexStageRoute,
    environ: Mapping[str, str],
) -> CodexHomeIdentity:
    """Check the dedicated settings only. Credential files are owned by Codex."""
    _require_route(route)
    try:
        personal = Path.home().resolve()
        personal_homes = {(personal / ".codex").resolve()}
        if existing := environ.get("CODEX_HOME"):
            personal_homes.add(Path(existing).expanduser().resolve())
        overlaps_personal = any(
            home.is_relative_to(candidate) or candidate.is_relative_to(home)
            for candidate in personal_homes
        )
        if not _real_directory(home) or home == personal or overlaps_personal:
            raise CodexProtocolError("Codex app-server requires a separate dedicated home")
        if any((home / name).exists() or (home / name).is_symlink() for name in _HOME_INSTRUCTIONS):
            raise CodexProtocolError("Codex app-server home contains unapproved instructions")
        directory = home.stat()
        config = _read_dedicated_config(home / "config.toml")
        if len(config) > _MAX_CONFIG_BYTES or hashlib.sha256(config).hexdigest() != config_sha256:
            raise CodexProtocolError("Codex app-server dedicated settings changed")
        _check_dedicated_config(tomllib.loads(config.decode("utf-8")), route)
        if not os.path.samestat(directory, home.stat()):
            raise CodexProtocolError("Codex app-server dedicated home changed")
    except (OSError, ValueError, RuntimeError) as error:
        if isinstance(error, CodexProtocolError):
            raise
        raise CodexProtocolError(
            "Codex app-server dedicated home or settings are invalid"
        ) from None
    return CodexHomeIdentity(home, directory.st_dev, directory.st_ino, config_sha256)


def prepare_codex_app_server_launch(
    command: Sequence[str],
    *,
    neutral_cwd: Path,
    home: Path,
    config_sha256: str,
    route: CodexStageRoute,
    environ: Mapping[str, str],
) -> tuple[dict[str, str], CodexHomeIdentity]:
    """Prepare child-only startup values before the parent starts the owned child."""
    if not is_codex_app_server_command(command) or not Path(command[0]).is_absolute():
        raise CodexProtocolError("Codex app-server requires an exact direct executable")
    try:
        has_ambient_config = any(
            (ancestor / name).exists() or (ancestor / name).is_symlink()
            for ancestor in (neutral_cwd, *neutral_cwd.parents)
            for name in _AMBIENT_CONFIG
        )
        if not _real_directory(neutral_cwd) or has_ambient_config or any(neutral_cwd.iterdir()):
            raise CodexProtocolError("Codex app-server requires a neutral startup directory")
    except (OSError, RuntimeError) as error:
        if isinstance(error, CodexProtocolError):
            raise
        raise CodexProtocolError("Codex app-server startup directory is unavailable") from None
    if home.is_relative_to(neutral_cwd) or neutral_cwd.is_relative_to(home):
        raise CodexProtocolError("Codex app-server neutral directory overlaps its home")
    identity = codex_app_server_home_identity(home, config_sha256, route, environ)
    child_env = {name: environ[name] for name in _INHERITED_ENV if name in environ}
    child_env.update(dict.fromkeys(_ISOLATED_ENV, str(neutral_cwd)))
    child_env["CODEX_HOME"] = str(home)
    return child_env, identity


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise CodexProtocolError("Codex app-server frame has an invalid object")
    return value


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise CodexProtocolError("Codex app-server frame has an invalid identity")
    if not value.isascii() or any(not 33 <= ord(character) <= 126 for character in value):
        raise CodexProtocolError("Codex app-server frame has an invalid identity")
    return value


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            raise CodexProtocolError("Codex app-server frame repeats a field")
        result[name] = value
    return result


def _reject_nonfinite_json(_token: str) -> object:
    raise CodexProtocolError("Codex app-server frame has an invalid JSON number")


def _read_frame(line: bytes) -> dict[str, object]:
    if not line or len(line) > _MAX_FRAME_BYTES or not line.endswith(b"\n"):
        raise CodexProtocolError("Codex app-server frame is unavailable or exceeds the limit")
    try:
        return _object(
            json.loads(
                line.decode("utf-8"),
                object_pairs_hook=_unique_json_object,
                parse_constant=_reject_nonfinite_json,
            )
        )
    except (ValueError, RecursionError):
        raise CodexProtocolError("Codex app-server frame is invalid JSON") from None


class _Stdio:
    """Frame bounded binary pipes on both Windows and POSIX."""

    def __init__(
        self, stdin: IO[bytes], stdout: IO[bytes], deadline: float,
        monitor: Callable[[], None] | None,
    ) -> None:
        self._stdin = stdin
        self._stdout = stdout
        self._deadline = deadline
        self._monitor = monitor
        self._frames: queue.Queue[bytes] = queue.Queue(maxsize=8)
        self._closed = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        while not self._closed.is_set():
            try:
                line = self._stdout.readline(_MAX_FRAME_BYTES + 1)
                self._frames.put(line, timeout=max(0.0, self._deadline - time.monotonic()))
            except (OSError, ValueError, OverflowError, queue.Full):
                return
            if not line or len(line) > _MAX_FRAME_BYTES:
                return

    def _remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if self._closed.is_set() or remaining <= 0:
            raise CodexProtocolError("Codex app-server exchange expired or closed")
        return remaining

    def receive(self) -> dict[str, object]:
        line = self._wait(self._frames)
        return _read_frame(line)

    def send(self, frame: Mapping[str, object]) -> None:
        try:
            payload = (json.dumps(frame, allow_nan=False, separators=(",", ":")) + "\n").encode()
        except (ValueError, TypeError, RecursionError):
            raise CodexProtocolError("Codex app-server request is invalid") from None
        if len(payload) > _MAX_FRAME_BYTES:
            raise CodexProtocolError("Codex app-server request exceeds the limit")
        completed: queue.Queue[bool] = queue.Queue(maxsize=1)
        if self._monitor is not None:
            self._monitor()
        self._remaining()
        threading.Thread(target=self._write, args=(payload, completed), daemon=True).start()
        if not self._wait(completed):
            raise CodexProtocolError("Codex app-server request could not be written")

    def _wait(self, source: queue.Queue[_QueueValue]) -> _QueueValue:
        while True:
            if self._monitor is not None:
                self._monitor()
            remaining = self._remaining()
            try:
                return source.get(timeout=min(remaining, 0.1) if self._monitor is not None else remaining)
            except queue.Empty:
                if self._monitor is None:
                    raise CodexProtocolError("Codex app-server response timed out") from None

    def _write(self, payload: bytes, completed: queue.Queue[bool]) -> None:
        try:
            accepted = self._stdin.write(payload) == len(payload)
            self._stdin.flush()
        except (OSError, ValueError):
            accepted = False
        completed.put_nowait(accepted)

    def close(self) -> None:
        # The process owner closes or terminates the real child to unblock pipe IO.
        self._closed.set()


def _require_route(route: CodexStageRoute) -> None:
    for value in (route.actor_id, route.account_id, route.model, route.permission_profile):
        _identifier(value)
    if (
        route.backend_origin != _CHATGPT_ORIGIN
        or route.account_routing_override != "NO_CONSTRAINT"
        or route.sandbox not in {"readOnly", "workspaceWrite"}
        or route.permission_profile.startswith(":")
    ):
        raise CodexProtocolError("Codex app-server route or permission profile is unsupported")


def _check_route_configuration(config: dict[str, object], route: CodexStageRoute) -> None:
    if config.get("model") != route.model or config.get("model_provider") != "openai":
        raise CodexProtocolError("Codex app-server effective model or provider changed")
    if (
        config.get("forced_login_method") != "chatgpt"
        or config.get("cli_auth_credentials_store") != "file"
        or config.get("web_search") != "disabled"
        or config.get("chatgpt_base_url") not in _CHATGPT_ENDPOINTS
        or config.get("model_providers") not in (None, {})
        or config.get("model_catalog_json") is not None
        or config.get("openai_base_url") is not None
        or config.get("service_tier") not in (None, "default")
    ):
        raise CodexProtocolError("Codex app-server configuration changed the approved boundary")


def _thread_matches(result: dict[str, object], route: CodexStageRoute, cwd: Path) -> str:
    thread = _object(result.get("thread"))
    thread_id = _identifier(thread.get("id"))
    profile = _object(result.get("activePermissionProfile"))
    sandbox = _object(result.get("sandbox"))
    response_cwd = result.get("cwd")
    if (
        thread.get("sessionId") != thread_id
        or thread.get("ephemeral") is not True
        or thread.get("modelProvider") != "openai"
        or result.get("modelProvider") != "openai"
        or result.get("model") != route.model
        or not isinstance(response_cwd, str)
        or Path(response_cwd) != cwd
    ):
        raise CodexProtocolError("Codex app-server thread changed the approved route")
    if (
        result.get("approvalPolicy") != "never"
        or profile.get("id") != route.permission_profile
        or sandbox.get("type") != route.sandbox
        or sandbox.get("networkAccess") is not False
    ):
        raise CodexProtocolError("Codex app-server thread changed approved permissions")
    return thread_id


class _TurnEvents:
    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        self.turn_id: str | None = None
        self.completed = False
        self._seen_items: set[str] = set()
        self._final: list[tuple[str, str]] = []
        self._unphased: list[tuple[str, str]] = []

    def bind(self, turn_id: str) -> None:
        if self.turn_id is not None and self.turn_id != turn_id:
            raise CodexProtocolError("Codex app-server event belongs to another turn")
        self.turn_id = turn_id

    def notice_before_input(self, method: str, params: dict[str, object]) -> None:
        if method not in _THREAD_NOTICES:
            raise CodexProtocolError("Codex app-server produced task activity before input")
        self.notice(method, params)

    def notice_before_turn_reply(self, method: str, params: dict[str, object]) -> None:
        if method not in _THREAD_NOTICES and method != "turn/started":
            raise CodexProtocolError("Codex app-server emitted a result before its turn reply")
        self.notice(method, params)

    def notice(self, method: str, params: dict[str, object]) -> None:
        if method == "thread/started":
            actual_thread = _object(params.get("thread")).get("id")
        else:
            actual_thread = params.get("threadId")
        if actual_thread != self.thread_id:
            raise CodexProtocolError("Codex app-server event belongs to another thread")
        if method in _THREAD_NOTICES:
            return
        if self.completed:
            raise CodexProtocolError("Codex app-server sent activity after turn completion")
        turn = _object(params.get("turn")) if method in {"turn/started", "turn/completed"} else None
        self.bind(_identifier(turn.get("id") if turn is not None else params.get("turnId")))
        if method == "turn/completed":
            if turn is None or turn.get("status") != "completed" or turn.get("error") is not None:
                raise CodexProtocolError("Codex app-server turn did not complete successfully")
            self.completed = True
        elif method == "item/completed":
            self._item(_object(params.get("item")))
        elif method not in _TURN_NOTICES:
            raise CodexProtocolError("Codex app-server sent an unexpected turn event")

    def _item(self, item: dict[str, object]) -> None:
        item_id = _identifier(item.get("id"))
        if item_id in self._seen_items or len(self._seen_items) >= _MAX_TURN_ITEMS:
            raise CodexProtocolError("Codex app-server turn repeated or exceeded its item limit")
        self._seen_items.add(item_id)
        if item.get("type") != "agentMessage" or item.get("phase") == "commentary":
            return
        body = item.get("text")
        if not isinstance(body, str) or not body.strip():
            raise CodexProtocolError("Codex app-server returned an empty assistant result")
        if item.get("phase") == "final_answer":
            self._final.append((item_id, body))
        elif item.get("phase") is None:
            self._unphased.append((item_id, body))
        if len(self._final) > 1 or len(self._unphased) > 1:
            raise CodexProtocolError("Codex app-server returned multiple assistant results")

    def result(self) -> CodexTurnResult:
        answer = self._final or self._unphased
        if self.turn_id is None or not self.completed or len(answer) != 1:
            raise CodexProtocolError("Codex app-server has no exact completed assistant result")
        item_id, body = answer[0]
        return CodexTurnResult(self.thread_id, self.turn_id, item_id, body)


_Notice = Callable[[str, dict[str, object]], None]


class CodexAppServer:
    """Drive the exact startup and turn on one child already bound in the ledger.

    The caller owns the launch, process binding, host permission proof and cleanup.
    The revalidator checks the current durable records before every task boundary.
    """

    def __init__(
        self, child: subprocess.Popen[bytes], *, timeout: float,
        monitor: Callable[[], None] | None = None,
    ) -> None:
        if (
            child.stdin is None
            or child.stdout is None
            or not math.isfinite(timeout)
            or not 0 < timeout < threading.TIMEOUT_MAX
        ):
            raise CodexProtocolError("Codex app-server requires owned binary stdio and a deadline")
        self._child = child
        self._stdio = _Stdio(child.stdin, child.stdout, time.monotonic() + timeout, monitor)
        self._request_id = 0
        self._route: CodexStageRoute | None = None
        self._identity: CodexIdentity | None = None
        self._account_observed = False
        self._turn_used = False

    def close(self) -> None:
        self._stdio.close()

    def _request(
        self, method: str, params: Mapping[str, object], notice: _Notice | None = None
    ) -> dict[str, object]:
        request_id = self._request_id
        self._request_id += 1
        self._stdio.send({"id": request_id, "method": method, "params": params})
        while True:
            message = self._stdio.receive()
            if "method" in message:
                self._notice(message, notice)
                continue
            if (
                type(message.get("id")) is not int
                or message["id"] != request_id
                or "error" in message
            ):
                raise CodexProtocolError("Codex app-server rejected or mismatched the request")
            return _object(message.get("result"))

    def _notice(self, message: dict[str, object], notice: _Notice | None) -> None:
        method = _identifier(message.get("method"))
        if "id" in message or "result" in message or "error" in message:
            raise CodexProtocolError("Codex app-server made an unapproved request")
        params = _object(message.get("params"))
        if method in _IGNORABLE_NOTICES:
            return
        if method == "account/updated" and not self._account_observed:
            if params.get("authMode") == "chatgpt" and params.get("reason") in (
                None,
                "workspaceRoutingReady",
            ):
                return
        if notice is not None and method in _WORKLOAD_EVENTS:
            notice(method, params)
            return
        raise CodexProtocolError("Codex app-server sent an unexpected notice or changed identity")

    def _account(self, route: CodexStageRoute, notice: _Notice | None = None) -> CodexIdentity:
        result = self._request("account/read", {"refreshToken": False}, notice)
        account = _object(result.get("account"))
        routing = _object(result.get("workspaceRouting"))
        if account.get("type") != "chatgpt" or result.get("requiresOpenaiAuth") is not True:
            raise CodexProtocolError("Codex app-server has no authorized subscription account")
        identity = CodexIdentity(
            _identifier(result.get("userId")),
            _identifier(routing.get("chatgptAccountId")),
            _identifier(routing.get("backendOrigin")),
            _identifier(routing.get("accountRoutingOverride")),
            route.model,
        )
        if identity != CodexIdentity(
            route.actor_id,
            route.account_id,
            route.backend_origin,
            route.account_routing_override,
            route.model,
        ):
            raise CodexProtocolError("Codex app-server account or backend changed")
        self._account_observed = True
        return identity

    def _configuration(
        self, route: CodexStageRoute, cwd: Path | None, notice: _Notice | None
    ) -> None:
        params: dict[str, object] = {"includeLayers": False}
        if cwd is not None:
            params["cwd"] = str(cwd)
        config = _object(self._request("config/read", params, notice).get("config"))
        _check_route_configuration(config, route)

    def qualify(self, expected: CodexStageRoute) -> CodexIdentity:
        if self._route is not None:
            raise CodexProtocolError("Codex app-server cannot be initialized again")
        _require_route(expected)
        self._route = expected
        self._request(
            "initialize",
            {
                "clientInfo": {"name": "stagemesh", "title": "StageMesh", "version": "1"},
                "capabilities": {
                    "experimentalApi": True,
                    "optOutNotificationMethods": [
                        "item/agentMessage/delta",
                        "item/reasoning/summaryTextDelta",
                        "item/reasoning/summaryPartAdded",
                        "item/reasoning/textDelta",
                        "item/commandExecution/outputDelta",
                        "item/plan/delta",
                    ],
                },
            },
        )
        self._stdio.send({"method": "initialized", "params": {}})
        account = self._account(expected)
        self._configuration(expected, None, None)
        self._identity = account
        return account

    def _revalidate(
        self,
        route: CodexStageRoute,
        check: Callable[[CodexIdentity], bool],
        cwd: Path | None,
        notice: _Notice | None = None,
    ) -> None:
        if self._identity is None or self._child.poll() is not None or not check(self._identity):
            raise CodexProtocolError("Codex app-server durable qualification is no longer current")
        account = self._account(route, notice)
        self._configuration(route, cwd, notice)
        if self._child.poll() is not None or not check(account):
            raise CodexProtocolError("Codex app-server durable qualification is no longer current")

    def run_turn(
        self,
        prompt: str,
        cwd: Path,
        revalidate: Callable[[CodexIdentity], bool],
        *,
        output_schema: Mapping[str, object] | None = None,
    ) -> CodexTurnResult:
        route = self._route
        if (
            route is None
            or self._identity is None
            or self._turn_used
            or not cwd.is_absolute()
            or not prompt.strip()
        ):
            raise CodexProtocolError("Codex app-server turn has no unused qualified attempt")
        self._turn_used = True
        self._revalidate(route, revalidate, cwd)
        start_notices: list[tuple[str, dict[str, object]]] = []

        def record_thread_notice(method: str, params: dict[str, object]) -> None:
            if method not in _THREAD_NOTICES or len(start_notices) >= 8:
                raise CodexProtocolError("Codex app-server produced unexpected startup activity")
            start_notices.append((method, params))

        start = self._request(
            "thread/start",
            {
                "model": route.model,
                "modelProvider": "openai",
                "cwd": str(cwd),
                "approvalPolicy": "never",
                "permissions": route.permission_profile,
                "ephemeral": True,
            },
            record_thread_notice,
        )
        thread_id = _thread_matches(start, route, cwd)
        events = _TurnEvents(thread_id)
        for method, notice in start_notices:
            events.notice(method, notice)
        params: dict[str, object] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt}],
        }
        if output_schema is not None:
            params["outputSchema"] = dict(output_schema)
        self._revalidate(route, revalidate, cwd, events.notice_before_input)
        reply = _object(
            self._request("turn/start", params, events.notice_before_turn_reply).get("turn")
        )
        events.bind(_identifier(reply.get("id")))
        if reply.get("status") != "inProgress" or reply.get("error") is not None:
            raise CodexProtocolError("Codex app-server failed to start its exact turn")
        while not events.completed:
            self._notice(self._stdio.receive(), events.notice)
        self._revalidate(route, revalidate, cwd, events.notice)
        return events.result()
