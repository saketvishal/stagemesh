"""Read immutable direct, delegated and planning-only scope manifests from Git."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

from .git import GitError, GitWorkspace

_REVISION = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_CHANGE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,199}")
_CONTROL_DIRS = frozenset({".git", ".stagemesh", ".codex", ".agents"})
_WINDOWS_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{number}" for number in range(1, 10)}
    | {f"LPT{number}" for number in range(1, 10)}
)


class ScopeManifestError(ValueError):
    pass


@dataclass(frozen=True)
class ScopeManifest:
    kind: str
    blob_sha: str
    files: tuple[tuple[str, str], ...] = ()
    children: tuple[str, ...] = ()


def read_scope_manifest(
    project: Path,
    authority_revision: str,
    base_revision: str,
    path: str,
) -> ScopeManifest:
    """Read one unchanged manifest blob and verify its operations against the base tree."""
    return ScopeManifestReader(project, base_revision).read(authority_revision, path)


class ScopeManifestReader:
    """Reuse proven ancestry and exact tree entries inside a single workload audit."""

    def __init__(self, project: Path, base_revision: str, manifest_paths: tuple[str, ...] = ()) -> None:
        if not _REVISION.fullmatch(base_revision):
            raise ScopeManifestError("manifest revisions must be full lowercase Git object ids")
        if not all(literal_path(path) for path in manifest_paths):
            raise ScopeManifestError("manifest path must be a bounded literal project path")
        self.git = GitWorkspace(project)
        self.base_revision = base_revision
        self._manifest_paths = tuple(sorted(set(manifest_paths)))
        self._ancestors: set[str] = set()
        self._tree_entries: dict[str, dict[str, tuple[str, str]]] = {}

    def has_ancestor(self, revision: str) -> bool:
        if not _REVISION.fullmatch(revision):
            return False
        if revision not in self._ancestors:
            result = self.git.run(
                "--no-replace-objects", "merge-base", "--is-ancestor", revision, self.base_revision,
                check=False,
            )
            if result.returncode:
                return False
            self._ancestors.add(revision)
        return True

    def _manifest_entry(self, revision: str, path: str) -> tuple[str, str] | None:
        if path not in self._manifest_paths:
            return _read_entries(self.git, revision, (path,)).get(path)
        if revision not in self._tree_entries:
            self._tree_entries[revision] = _read_entries(self.git, revision, self._manifest_paths)
        return self._tree_entries[revision].get(path)

    def read(self, authority_revision: str, path: str) -> ScopeManifest:
        if not _REVISION.fullmatch(authority_revision):
            raise ScopeManifestError("manifest revisions must be full lowercase Git object ids")
        if not literal_path(path):
            raise ScopeManifestError("manifest path must be a bounded literal project path")
        try:
            if not self.has_ancestor(authority_revision):
                raise ScopeManifestError(
                    "manifest authority revision must be an ancestor of the workload base"
                )
            authority = self._manifest_entry(authority_revision, path)
            current = self._manifest_entry(self.base_revision, path)
            if authority is None or authority[0] not in {"100644", "100755"}:
                raise ScopeManifestError("scope manifest is missing from its authority revision")
            if current != authority:
                raise ScopeManifestError("scope manifest changed after its authority revision")
            size = int(self.git.run("--no-replace-objects", "cat-file", "-s", authority[1]).stdout.strip())
            if size > 64_000:
                raise ScopeManifestError("scope manifest exceeds 64000 bytes")
            source = self.git.run(
                "--no-replace-objects", "cat-file", "blob", authority[1], encoding="utf-8"
            ).stdout
            manifest = parse_scope_manifest(source, authority[1])
            if manifest.kind == "direct":
                _verify_operations(self.git, self.base_revision, manifest.files)
            return manifest
        except (GitError, OSError, UnicodeDecodeError, ValueError) as exc:
            if isinstance(exc, ScopeManifestError):
                raise
            raise ScopeManifestError("Git could not read the immutable scope manifest") from exc


def parse_scope_manifest(source: str, blob_sha: str = "") -> ScopeManifest:
    try:
        raw: object = json.loads(source, object_pairs_hook=_distinct_fields)
    except (TypeError, ValueError) as exc:
        raise ScopeManifestError(
            "scope manifest must contain valid JSON with distinct keys"
        ) from exc
    if not isinstance(raw, dict):
        raise ScopeManifestError("scope manifest root must be an object")
    unknown = set(raw) - {"scope", "files", "children"}
    if unknown:
        raise ScopeManifestError(
            "scope manifest contains unsupported fields: " + ", ".join(sorted(unknown))
        )
    kind = raw.get("scope", "direct")
    if kind not in {"direct", "delegated", "planning-only"}:
        raise ScopeManifestError("scope manifest scope must be direct, delegated, or planning-only")
    files = _files(raw.get("files", []))
    children = _children(raw.get("children", []))
    if kind == "direct" and (not files or children):
        raise ScopeManifestError("direct scope requires files and forbids children")
    if kind == "delegated" and (files or not children):
        raise ScopeManifestError("delegated scope requires children and an empty files list")
    if kind == "planning-only" and (files or children):
        raise ScopeManifestError("planning-only scope forbids files and children")
    return ScopeManifest(kind, blob_sha, files, children)


def literal_path(value: object) -> TypeGuard[str]:
    if not isinstance(value, str) or not value or value.strip() != value or len(value) > 1024:
        return False
    if any(char in value for char in '\\:*?[]<>|"\r\n\t\0'):
        return False
    parts = value.split("/")
    return bool(
        all(part not in {"", ".", ".."} and not part.endswith((" ", ".")) for part in parts)
        and not any(part.casefold() in _CONTROL_DIRS for part in parts)
        and not any(part.split(".", 1)[0].upper() in _WINDOWS_DEVICES for part in parts)
    )


def _files(value: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list) or len(value) > 256:
        raise ScopeManifestError("scope manifest files must be a bounded list")
    entries: dict[str, tuple[str, str]] = {}
    for item in value:
        if not isinstance(item, dict) or set(item) != {"path", "operation"}:
            raise ScopeManifestError("scope manifest file entries require only path and operation")
        path, operation = item.get("path"), item.get("operation")
        if not literal_path(path) or operation not in {"create", "modify", "delete"}:
            raise ScopeManifestError(
                "scope manifest files require literal paths and supported operations"
            )
        assert isinstance(path, str) and isinstance(operation, str)
        folded = path.casefold()
        if folded in entries:
            raise ScopeManifestError(
                "scope manifest file paths must be case-insensitively distinct"
            )
        entries[folded] = (path, operation)
    return tuple(sorted(entries.values()))


def _children(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > 256:
        raise ScopeManifestError("scope manifest children must be a bounded list")
    children: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _CHANGE_ID.fullmatch(item) or item in children:
            raise ScopeManifestError("scope manifest children must be distinct change identifiers")
        children.append(item)
    return tuple(children)


def _verify_operations(
    git: GitWorkspace,
    base_revision: str,
    entries: tuple[tuple[str, str], ...],
) -> None:
    base_entries = _read_entries(git, base_revision, tuple(path for path, _ in entries))
    for path, operation in entries:
        existing = base_entries.get(path)
        if operation == "create" and existing is not None:
            raise ScopeManifestError(
                f"manifest create operation conflicts with the base tree: {path}"
            )
        if operation in {"modify", "delete"} and (
            existing is None or existing[0] not in {"100644", "100755"}
        ):
            raise ScopeManifestError(
                f"manifest {operation} operation lacks a regular base file: {path}"
            )


def _read_entries(
    git: GitWorkspace, revision: str, paths: tuple[str, ...]
) -> dict[str, tuple[str, str]]:
    result: dict[str, tuple[str, str]] = {}
    chunk: list[str] = []
    size = 0
    for path in paths:
        # Keep literal pathspecs well below Windows' UTF-16 command line limit.
        weight = 2 * len(path) + 4
        if chunk and size + weight > 12_000:
            result.update(_read_entry_batch(git, revision, chunk))
            chunk = []
            size = 0
        chunk.append(path)
        size += weight
    if chunk:
        result.update(_read_entry_batch(git, revision, chunk))
    return result


def _read_entry_batch(git: GitWorkspace, revision: str, paths: list[str]) -> dict[str, tuple[str, str]]:
    output = git.run(
        "--no-replace-objects", "--literal-pathspecs", "ls-tree", "-z", revision, "--", *paths,
        encoding="utf-8",
    ).stdout
    requested = set(paths)
    entries: dict[str, tuple[str, str]] = {}
    for line in output.split("\0"):
        metadata, separator, name = line.partition("\t")
        if separator and name in requested:
            mode, kind, oid = metadata.split()
            if kind == "blob":
                entries[name] = (mode, oid)
    return entries


def _distinct_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return result
