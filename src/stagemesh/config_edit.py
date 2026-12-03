"""Serialize supported CLI edits to an existing project configuration file."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import count
from pathlib import Path

from .concurrency import IntegrationLock, IntegrationLockTimeout
from .config import ConfigValidationError


class ConfigConflictError(ConfigValidationError):
    """The config is locked by another writer or has changed since it was read."""


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _regular_file(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ConfigValidationError("config and its lock must be regular files without links")
    return info


def _snapshot(path: Path) -> tuple[bytes | None, int]:
    info = _regular_file(path)
    if info is None:
        return None, 0o600
    return path.read_bytes(), stat.S_IMODE(info.st_mode)


def _decode_config(raw: bytes | None) -> dict[str, object]:
    if raw is None:
        return {}
    try:
        loaded = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise ConfigValidationError("config file must be valid JSON") from exc
    if not isinstance(loaded, dict):
        raise ConfigValidationError("config root must be an object")
    return loaded


@dataclass(frozen=True)
class _ConfigEdit:
    path: Path
    data: dict[str, object]
    original: bytes | None
    mode: int

    def _check_original(self) -> None:
        if _snapshot(self.path) != (self.original, self.mode):
            raise ConfigConflictError("config changed during the edit; retry with the current config")

    def write(
        self,
        *,
        validate: Callable[[Path], object] | None = None,
        backup: bool = False,
        sort_keys: bool = False,
    ) -> tuple[bool, Path | None]:
        rendered = (json.dumps(self.data, indent=2, sort_keys=sort_keys) + "\n").encode("utf-8")
        self._check_original()
        if rendered == self.original:
            return False, None
        backup_path = None
        with _stage_bytes(self.path, rendered) as temporary:
            try:
                if validate is not None:
                    validate(temporary)
                if backup and self.original is not None:
                    backup_path = _write_backup(self.path, self.original)
                temporary.chmod(self.mode)
                self._check_original()
                os.replace(temporary, self.path)
            except (OSError, ConfigValidationError):
                if backup_path is not None:
                    backup_path.unlink()
                raise
        return True, backup_path


@contextmanager
def _stage_bytes(path: Path, content: bytes) -> Iterator[Path]:
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        yield temporary
    finally:
        if os.name == "nt" and temporary.exists():
            temporary.chmod(stat.S_IWRITE)
        temporary.unlink(missing_ok=True)


def _write_backup(path: Path, content: bytes) -> Path:
    with _stage_bytes(path, content) as temporary:
        for index in count():
            suffix = f".bak.{index}" if index else ".bak"
            candidate = path.with_name(path.name + suffix)
            try:
                # Windows rename fails if the destination exists. POSIX rename would overwrite it.
                if os.name == "nt":
                    temporary.rename(candidate)
                else:
                    os.link(temporary, candidate)
            except FileExistsError:
                continue
            return candidate
    raise AssertionError("unreachable")


@contextmanager
def edit_config(path: Path) -> Iterator[_ConfigEdit]:
    """Read and publish config updates under the same lock for every supported writer."""
    try:
        parent = path.parent
        parent.mkdir(parents=True, exist_ok=True)
        if _linked(parent.lstat()):
            raise ConfigValidationError("config directory must be a real directory without links")
        path = parent.resolve() / path.name
        lock_path = path.with_name(f".{path.name}.lock")
        _regular_file(lock_path)
        # Keep a stable sidecar across replacements and process exits.
        with IntegrationLock(lock_path, timeout_seconds=0).hold("config edit"):
            _regular_file(lock_path)
            original, mode = _snapshot(path)
            yield _ConfigEdit(path, _decode_config(original), original, mode)
    except IntegrationLockTimeout as exc:
        raise ConfigConflictError("config is being updated by another command; retry") from exc
    except OSError as exc:
        raise ConfigValidationError("config could not be safely updated") from exc
