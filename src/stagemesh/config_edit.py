"""Serialize supported CLI edits to an existing project configuration file."""

from __future__ import annotations

import hashlib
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
from .config import ConfigConflictError as ConfigConflictError
from .config import ConfigValidationError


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


@dataclass(frozen=True)
class ConfigSnapshot:
    original: bytes | None
    mode: int
    identity: tuple[int, ...]


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mode, info.st_mtime_ns, info.st_ctime_ns


def _snapshot(path: Path) -> ConfigSnapshot:
    info = _regular_file(path)
    if info is None:
        return ConfigSnapshot(None, 0o600, ())
    identity = _file_identity(info)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = _file_identity(os.fstat(stream.fileno()))
        # Windows reports different ctime meanings through path and handle stat.
        if opened[:-1] != identity[:-1]:
            raise ConfigConflictError("config changed while it was read")
        raw = stream.read()
        if _file_identity(os.fstat(stream.fileno())) != opened:
            raise ConfigConflictError("config changed while it was read")
    current = _regular_file(path)
    if current is None or _file_identity(current) != identity:
        raise ConfigConflictError("config changed while it was read")
    return ConfigSnapshot(raw, stat.S_IMODE(info.st_mode), identity)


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


def read_config_snapshot(path: Path) -> tuple[ConfigSnapshot, dict[str, object]]:
    """Read the guarded config for preview without creating its directory or lock."""
    try:
        info = path.parent.lstat()
    except FileNotFoundError:
        return ConfigSnapshot(None, 0o600, ()), {}
    if _linked(info):
        raise ConfigValidationError("config directory must be a real directory without links")
    snapshot = _snapshot(path)
    return snapshot, _decode_config(snapshot.original)


def config_replacement_witness(path: Path) -> tuple[list[int], str] | None:
    snapshot, _ = read_config_snapshot(path)
    if snapshot.original is None or not snapshot.identity[1]:
        return None
    # Rename can change ctime; the other fields identify the staged inode.
    return list(snapshot.identity[:-1]), hashlib.sha256(snapshot.original).hexdigest()


def config_file_identity(path: Path) -> tuple[int, ...]:
    info = _regular_file(path)
    return _file_identity(info) if info is not None else ()


@dataclass(frozen=True)
class _ConfigEdit:
    path: Path
    data: dict[str, object]
    snapshot: ConfigSnapshot

    def _check_original(self) -> None:
        if _snapshot(self.path) != self.snapshot:
            raise ConfigConflictError("config changed during the edit; retry with the current config")

    def _check_original_identity(self) -> None:
        if config_file_identity(self.path) != self.snapshot.identity:
            raise ConfigConflictError("config changed during the edit; retry with the current config")

    def write(
        self,
        *,
        validate: Callable[[Path], object] | None = None,
        before_replace: Callable[[], None] | None = None,
        prepare_replace: Callable[[Path, str], None] | None = None,
        final_check: Callable[[], None] | None = None,
        before_publication: Callable[[], None] | None = None,
        publication_deadline: Callable[[], None] | None = None,
        backup: bool = False,
        sort_keys: bool = False,
    ) -> tuple[bool, Path | None]:
        rendered = (json.dumps(self.data, indent=2, sort_keys=sort_keys) + "\n").encode("utf-8")
        self._check_original()
        if rendered == self.snapshot.original:
            return False, None
        backup_path = None
        with _stage_bytes(self.path, rendered) as temporary:
            try:
                if validate is not None:
                    validate(temporary)
                if backup and self.snapshot.original is not None:
                    backup_path = _write_backup(self.path, self.snapshot.original)
                temporary.chmod(self.snapshot.mode)
                staged_identity = config_file_identity(temporary) if before_publication is not None else ()
                self._check_original()
                if before_replace is not None:
                    before_replace()
                if prepare_replace is not None:
                    prepare_replace(temporary, hashlib.sha256(rendered).hexdigest())
                if before_replace is not None or prepare_replace is not None:
                    # A hashing or durable publication guard can take time.
                    self._check_original_identity()
                if final_check is not None:
                    final_check()
                    self._check_original_identity()
                if before_publication is not None:
                    before_publication()
                    self._check_original_identity()
                    if not staged_identity or config_file_identity(temporary) != staged_identity:
                        raise ConfigConflictError("staged configuration changed before publication")
                if publication_deadline is not None:
                    publication_deadline()
                os.replace(temporary, self.path)
            except (OSError, ValueError):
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
            snapshot = _snapshot(path)
            yield _ConfigEdit(path, _decode_config(snapshot.original), snapshot)
    except IntegrationLockTimeout as exc:
        raise ConfigConflictError("config is being updated by another command; retry") from exc
    except OSError as exc:
        raise ConfigValidationError("config could not be safely updated") from exc
