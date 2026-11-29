"""Expand project-owned validation rules against an existing literal task scope."""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase

from .contracts import ChangeContract, GateCommand, _matches

_TARGET = "{test_file}"
_LITERAL_PATH = re.compile(r"[A-Za-z0-9_@./ -]+")
_PATTERN_PATH = re.compile(r"[A-Za-z0-9_@./ *?-]+")
_RULE_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
_MAX_RULES = 32
_MAX_CHECKS = 64
_MAX_TIMEOUT_SECONDS = 86_400
_CONTROL_DIRS = frozenset({".stagemesh", ".git", ".codex", ".agents"})
SCOPED_WORKFLOW_UNVERIFIED = "scoped_workflow_unverified"


class ScopedTestTargetsMissing(RuntimeError):
    def __init__(self, paths: list[str], requirement: str = "scoped test must be a regular file", *, code: str = "scoped_test_missing"):
        self.paths = paths
        self.code = code
        super().__init__(requirement)


@dataclass(frozen=True)
class ScopedTestRule:
    name: str
    pattern: str
    command: tuple[str, ...]
    timeout_seconds: int


def parse_scoped_test_rules(raw: object) -> tuple[ScopedTestRule, ...]:
    if not isinstance(raw, dict) or len(raw) > _MAX_RULES:
        raise ValueError(f"scoped_test_rules must be an object with at most {_MAX_RULES} named rules")
    rules = [_parse_rule(name, rule) for name, rule in raw.items()]
    return tuple(sorted(rules, key=lambda rule: rule.name))


def _parse_rule(name: object, raw: object) -> ScopedTestRule:
    if not isinstance(name, str) or not _RULE_NAME.fullmatch(name):
        raise ValueError("scoped_test_rules names must be lowercase identifiers")
    prefix = f"scoped_test_rules.{name}"
    if not isinstance(raw, dict) or set(raw) - {"match", "command", "timeout_seconds"}:
        raise ValueError(f"{prefix} accepts only match, command and timeout_seconds")
    pattern = raw.get("match")
    if not isinstance(pattern, str) or not _safe_path(pattern, _PATTERN_PATH) or pattern == "*" or "**" in pattern:
        raise ValueError(f"{prefix}.match must name a relative file pattern without recursive wildcards")
    command = raw.get("command")
    if not _valid_command(command):
        raise ValueError(f"{prefix}.command must be a literal argument list ending in one {_TARGET}")
    timeout = raw.get("timeout_seconds", 120)
    if type(timeout) is not int or not 1 <= timeout <= _MAX_TIMEOUT_SECONDS:
        raise ValueError(f"{prefix}.timeout_seconds must be an integer from 1 through {_MAX_TIMEOUT_SECONDS}")
    assert isinstance(command, list)
    return ScopedTestRule(name, pattern, tuple(command), timeout)


def _valid_command(value: object) -> bool:
    return (
        isinstance(value, list) and 2 <= len(value) <= 32
        and all(isinstance(arg, str) and 0 < len(arg) <= 1024 and arg == arg.strip()
                and not any(ord(char) < 32 for char in arg) for arg in value)
        and value[-1] == _TARGET and all(_TARGET not in arg for arg in value[:-1])
    )


def _safe_path(path: str, alphabet: re.Pattern[str]) -> bool:
    parts = path.split("/")
    return (
        bool(alphabet.fullmatch(path))
        and all(part and part not in {".", ".."} and part == part.strip() and not part.endswith(".") for part in parts)
        and not any(part.casefold() in _CONTROL_DIRS for part in parts)
    )


def scoped_required_tests(
    contract: ChangeContract, rules: tuple[ScopedTestRule, ...], spec_paths: tuple[str, ...],
) -> tuple[GateCommand, ...]:
    """A rule grants a command for a target, never a target or a file operation."""
    if not rules or not contract.explicit or any(any(char in path for char in "*?[") for path in contract.allowed_files):
        return ()
    excluded = contract.exclusions + contract.forbidden_files + contract.protected_files + spec_paths
    operations = {path.replace("\\", "/"): operation for path, operation in contract.scope_file_operations}
    checks: list[GateCommand] = []
    for path in sorted({path.replace("\\", "/") for path in contract.allowed_files}):
        if _matches(path, excluded) or operations.get(path) == "delete":
            continue
        matching = [rule for rule in rules if _rule_matches(path, rule.pattern)]
        if len(matching) > 1:
            names = ", ".join(rule.name for rule in matching)
            raise ValueError(f"scoped test rules overlap for {path}: {names}")
        if matching:
            if not _safe_path(path, _LITERAL_PATH):
                raise ValueError(f"scoped test rule {matching[0].name} matched an unsupported path: {path!r}")
            rule = matching[0]
            checks.append(GateCommand(f"scoped:{rule.name}:{path}", [*rule.command[:-1], f"./{path}"], rule.timeout_seconds))
            if len(checks) > _MAX_CHECKS:
                raise ValueError(f"scoped test rules selected more than {_MAX_CHECKS} files")
    return tuple(checks)


def _rule_matches(path: str, pattern: str) -> bool:
    parts, patterns = path.split("/"), pattern.split("/")
    return len(parts) == len(patterns) and all(fnmatchcase(part, match) for part, match in zip(parts, patterns, strict=True))
