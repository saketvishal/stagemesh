from __future__ import annotations

import hashlib
import os
import subprocess
import time
from pathlib import Path

from .attribution import GitAttribution
from .git_identity import identity_env_for, sanitize_commit_message, stage_mesh_commit_env_for

_TRANSIENT_RETRIES = 4

# Subcommands that create commits (and so need an author/committer). Their identity is supplied per command through the environment
# by the project identity policy (see git_identity); StageMesh never writes user.name / user.email into any git config.
_HISTORY_WRITING = frozenset({"commit", "rebase", "merge", "cherry-pick", "revert", "am", "stash", "pull", "tag"})


def _subcommand(args: tuple[str, ...]) -> str | None:
    """The git subcommand in `args`, skipping global options such as `-c key=value` and `-C path`."""
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in {"-c", "-C", "--git-dir", "--work-tree"}:
            skip = True
        elif not arg.startswith("-"):
            return arg
    return None


def _sets_identity_inline(args: tuple[str, ...]) -> bool:
    return any(a == "-c" and i + 1 < len(args) and args[i + 1].startswith(("user.name=", "user.email=")) for i, a in enumerate(args))


def _has_short_option(args: tuple[str, ...], option: str) -> bool:
    """Recognize a one-letter option even when Git permits it in a combined option group."""
    for arg in args:
        if arg == "--":
            return False
        if arg.startswith("-") and not arg.startswith("--") and option in arg[1:]:
            return True
    return False


def destructive_operation(args: tuple[str, ...]) -> str | None:
    """Name a command that can discard work or rewrite history; callers must supply an explicit reason."""
    command = _subcommand(args)
    if command == "reset" and "--hard" in args:
        return "RESET_HARD"
    if command == "clean" and ("--force" in args or _has_short_option(args, "f")):
        return "CLEAN"
    if command == "rebase":
        return "REBASE_ABORT" if "--abort" in args else "HISTORY_REWRITE"
    if command == "worktree" and "remove" in args and ("--force" in args or _has_short_option(args, "f")):
        return "FORCED_WORKTREE_REMOVE"
    if command == "push" and (
        "--force" in args
        or _has_short_option(args, "f")
        or any(arg.startswith("--force-with-lease") for arg in args)
    ):
        return "FORCE_PUSH"
    if command == "branch" and ("--delete" in args or _has_short_option(args, "d") or _has_short_option(args, "D")):
        return "BRANCH_DELETE"
    if command == "update-ref" and "-d" in args:
        return "REF_DELETE"
    if command == "commit" and "--amend" in args:
        return "HISTORY_REWRITE"
    if command == "filter-branch":
        return "HISTORY_REWRITE"
    return None


def validate_destructive_reason(
    args: tuple[str, ...], destructive_reason: str | None
) -> str | None:
    """Reject a destructive command without an explicit bounded reason and return its classification."""
    destructive = destructive_operation(args)
    if destructive is not None and destructive_reason is None:
        raise GitValidationError(
            f"destructive git operation {destructive} requires an explicit destructive_reason"
        )
    if destructive_reason is not None:
        _validate_non_empty_string(destructive_reason, "destructive git reason", 500)
    return destructive


def _windows_longpaths(args: tuple[str, ...], windows: bool | None = None) -> list[str]:
    """Per-command `-c core.longpaths=true` on Windows: deep task-worktree paths otherwise make git fail with 'Filename too long'
    (for example `git rebase` reports `failed to stat '<sha>...<sha>'`). Nothing is written to any git config; a caller's own
    core.longpaths setting wins."""
    if not (os.name == "nt" if windows is None else windows) or any(a == "-c" and i + 1 < len(args) and args[i + 1].lower().startswith("core.longpaths=") for i, a in enumerate(args)):
        return []
    return ["-c", "core.longpaths=true"]


def _transient_file_error(stderr: str) -> bool:
    """Windows briefly denies access to .git files another git process (or a scanner) has open; the same command succeeds a moment later."""
    return "permission denied" in stderr.lower()


class GitError(RuntimeError):
    pass


class GitValidationError(ValueError):
    pass


def _validate_non_empty_string(value: str, field: str, max_length: int = 200) -> str:
    if not isinstance(value, str):
        raise GitValidationError(f"{field} must be a string")
    normalized = value.strip()
    if not normalized:
        raise GitValidationError(f"{field} must be a non-empty string")
    if len(normalized) > max_length:
        raise GitValidationError(f"{field} must be {max_length} characters or fewer")
    return normalized


class GitWorkspace:
    def __init__(self, path: Path):
        self.path = Path(path).resolve()

    def run(
        self,
        *args: str,
        check: bool = True,
        env: dict[str, str] | None = None,
        encoding: str | None = None,
        destructive_reason: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if not args:
            raise GitValidationError("git command must include at least one argument")
        validated_args = tuple(
            _validate_non_empty_string(arg, "git command argument", 1000)
            for arg in args
        )
        validate_destructive_reason(validated_args, destructive_reason)
        if env:
            for key, value in env.items():
                _validate_non_empty_string(key, "git environment key", 200)
                _validate_non_empty_string(value, f"git environment value for {key}", 1000)
        merged_env = os.environ.copy()
        # An unattended run must never wait on a credential prompt; a missing credential is an error, not a hang.
        # Inherited prompt settings are overridden; only an explicit per-call env may opt back in.
        merged_env.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"})
        merged_env.update(env or {})
        if _subcommand(validated_args) in _HISTORY_WRITING and not _sets_identity_inline(validated_args):
            merged_env.update(identity_env_for(self.path, merged_env))  # fills only what is unset; raises on a placeholder identity
        for attempt in range(_TRANSIENT_RETRIES + 1):
            result = subprocess.run(
                ["git", *_windows_longpaths(validated_args), *validated_args],
                cwd=self.path,
                text=True,
                encoding=encoding,  # None keeps the process locale; callers that need exact paths pass "utf-8" (git writes UTF-8)
                capture_output=True,
                check=False,
                env=merged_env,
            )
            if result.returncode == 0 or attempt == _TRANSIENT_RETRIES or not _transient_file_error(result.stderr):
                break
            time.sleep(0.1 * (attempt + 1))
        if check and result.returncode != 0:
            raise GitError(result.stderr.strip() or result.stdout.strip())
        return result

    def init_if_needed(self) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        if not (self.path / ".git").exists():
            self.run("init", encoding="utf-8")  # git reports the new repository path as UTF-8; identity resolves at commit

    def commit_all(self, message: str, attribution: GitAttribution | None = None) -> str:
        """Commit everything as the project identity (the repository owner), never as the provider that produced the change.

        `attribution` names the producing worker for StageMesh's own execution metadata; it is deliberately not turned into a commit
        author, because a fabricated author or Co-authored-by shows up on GitHub as a contributor.
        """
        message = sanitize_commit_message(_validate_non_empty_string(message, "commit message", 200))
        self.run("add", "-A")
        diff = self.run("diff", "--cached", "--quiet", check=False)
        if diff.returncode == 0:
            return self.head_or_synthetic()
        env = stage_mesh_commit_env_for(self.path) if attribution is not None else None
        self.run("commit", "-m", message, env=env)
        return self.head()

    def head(self) -> str:
        sha = self.run("rev-parse", "HEAD").stdout.strip()
        if not sha:
            raise GitError("git returned an empty HEAD")
        return sha

    def head_or_synthetic(self) -> str:
        result = self.run("rev-parse", "HEAD", check=False)
        if result.returncode == 0:
            return result.stdout.strip()
        digest = hashlib.sha1(str(self.path).encode("utf-8")).hexdigest()
        return f"synthetic-{digest}"

    def create_worktree(self, target: Path, ref: str = "HEAD") -> None:
        ref = _validate_non_empty_string(ref, "worktree ref", 200)
        target = Path(target).resolve()
        if target == self.path:
            raise GitValidationError("worktree target must differ from workspace path")
        if target in self.path.parents:
            raise GitValidationError("worktree target must not contain workspace path")
        if self.path in target.parents:
            raise GitValidationError("worktree target must not be inside workspace path")
        target.parent.mkdir(parents=True, exist_ok=True)
        self.run("worktree", "add", str(target), ref)
