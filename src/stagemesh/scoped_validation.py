"""Validate an exact candidate's file operations against an immutable scope manifest."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from .git import GitError, GitWorkspace
from .scope_manifest import literal_path

_REVISION = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_STATUS_OPERATIONS = {"A": "create", "M": "modify", "D": "delete"}


def candidate_operation_problem(
    project: Path,
    baseline_sha: str | None,
    candidate_sha: str,
    expected: Mapping[str, str],
) -> str | None:
    """Return one fail-closed mismatch without changing refs or reading a candidate manifest."""
    if (
        baseline_sha is None
        or not _REVISION.fullmatch(baseline_sha)
        or not _REVISION.fullmatch(candidate_sha)
    ):
        return "candidate_scope_identity: baseline and candidate must be full Git revisions"
    if not expected or any(
        not literal_path(path) or operation not in {"create", "modify", "delete"}
        for path, operation in expected.items()
    ):
        return "candidate_scope_manifest: immutable operation scope is malformed"
    git = GitWorkspace(project)
    try:
        for label, revision in (("baseline", baseline_sha), ("candidate", candidate_sha)):
            resolved = git.run(
                "--no-replace-objects", "rev-parse", "--verify", f"{revision}^{{commit}}"
            ).stdout.strip()
            if resolved != revision:
                return f"candidate_scope_identity: {label} revision is not exact"
        output = git.run(
            "--no-replace-objects",
            "--literal-pathspecs",
            "diff",
            "--name-status",
            "-z",
            "--no-renames",
            baseline_sha,
            candidate_sha,
            "--",
            encoding="utf-8",
        ).stdout
    except (GitError, OSError, UnicodeDecodeError):
        return "candidate_scope_git: exact candidate operations could not be read"
    fields = output.rstrip("\0").split("\0") if output else []
    if len(fields) % 2:
        return "candidate_scope_git: Git returned malformed operation data"
    for index in range(0, len(fields), 2):
        status, path = fields[index], fields[index + 1]
        actual = _STATUS_OPERATIONS.get(status)
        if actual is None:
            return f"candidate_scope_operation: unsupported Git operation {status} for {path}"
        wanted = expected.get(path)
        if wanted is None:
            return f"candidate_scope_path: {path} is outside the immutable manifest"
        if wanted != actual:
            return (
                f"candidate_scope_operation: {path} is {actual}, but the immutable manifest "
                f"requires {wanted}"
            )
    return None
