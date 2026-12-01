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
    if not _REVISION.fullmatch(authority_revision) or not _REVISION.fullmatch(base_revision):
        raise ScopeManifestError("manifest revisions must be full lowercase Git object ids")
    if not literal_path(path):
        raise ScopeManifestError("manifest path must be a bounded literal project path")
    git = GitWorkspace(project)
    try:
        if git.run(
            "--no-replace-objects",
            "merge-base",
            "--is-ancestor",
            authority_revision,
            base_revision,
            check=False,
        ).returncode:
            raise ScopeManifestError(
                "manifest authority revision must be an ancestor of the workload base"
            )
        authority = _tree_entry(git, authority_revision, path)
        current = _tree_entry(git, base_revision, path)
        if authority is None or authority[0] not in {"100644", "100755"}:
            raise ScopeManifestError("scope manifest is missing from its authority revision")
        if current != authority:
            raise ScopeManifestError("scope manifest changed after its authority revision")
        size = int(git.run("--no-replace-objects", "cat-file", "-s", authority[1]).stdout.strip())
        if size > 64_000:
            raise ScopeManifestError("scope manifest exceeds 64000 bytes")
        source = git.run(
            "--no-replace-objects", "cat-file", "blob", authority[1], encoding="utf-8"
        ).stdout
        manifest = parse_scope_manifest(source, authority[1])
        if manifest.kind == "direct":
            _verify_operations(git, base_revision, manifest.files)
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
    for path, operation in entries:
        existing = _tree_entry(git, base_revision, path)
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


def _tree_entry(git: GitWorkspace, revision: str, path: str) -> tuple[str, str] | None:
    line = git.run(
        "--no-replace-objects",
        "--literal-pathspecs",
        "ls-tree",
        "-z",
        revision,
        "--",
        path,
        encoding="utf-8",
    ).stdout.rstrip("\0")
    if not line:
        return None
    metadata, separator, name = line.partition("\t")
    if not separator or name != path:
        return None
    mode, kind, oid = metadata.split()
    return (mode, oid) if kind == "blob" else None


def _distinct_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return result
