"""Verify project spec approval independently of any generated implementation plan."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .contracts import ChangeContract, _matches
from .git import GitWorkspace
from .github import GitHubClient, UrlLibGitHubTransport

if TYPE_CHECKING:
    from .config import StageMeshConfig
    from .persistence import Store

APPROVED_SPEC_REQUIRED = "approved_project_spec_required"
MAX_SPEC_CHARS = 96_000
PROJECT_SPEC_VERIFIED_EVENT = "planning.project_spec_verified"
_PIN = re.compile(
    r"^Approved specification commit:\s*`?([0-9a-f]{40})`?[ \t]*"
    r"\(\[merged PR #([1-9][0-9]*)\]\(https://github\.com/([\w.-]+/[\w.-]+)/pull/\2\)\)",
    re.IGNORECASE | re.MULTILINE,
)
_SPEC_ISSUE = re.compile(r"^Governing specification issue:[ \t]*#([1-9][0-9]*)\b", re.IGNORECASE | re.MULTILINE)


class ApprovedProjectSpecError(ValueError):
    pass


@dataclass(frozen=True)
class ApprovedProjectSpec:
    commit: str
    paths: tuple[str, ...]
    digest: str
    prompt: str


def approved_project_spec(
    store: Store,
    project: Path,
    task_id: str,
    contract: ChangeContract,
    baseline_sha: str,
    config: StageMeshConfig,
    *,
    record: bool = False,
) -> ApprovedProjectSpec:
    task = store.get_task(task_id)
    if task is None or task["source"] != "github" or not str(task["source_id"]).isdigit():
        raise ApprovedProjectSpecError("approved-spec planning needs a GitHub implementation task")
    source_id = str(task["source_id"])
    source = store.source_state("github", source_id)
    if source.get("state") != "OPEN" or not source.get("eligible") or {"admission_pending", "source_unavailable"} & source.keys():
        raise ApprovedProjectSpecError("implementation issue approval evidence is unavailable from the source")
    if not source.get("planning_source_complete") or not isinstance(source.get("source_revision"), str):
        raise ApprovedProjectSpecError("refresh the complete implementation issue before using approved-spec planning")
    source_body = str(source["planning_source"])
    spec_id, commit, pr, repo = _pin(source_body)
    seen = getattr(store, "project_spec_source_ids", None)
    if seen is None or not {source_id, spec_id}.issubset(seen):
        raise ApprovedProjectSpecError("current GitHub source could not confirm both implementation and specification issues")
    if _pin(contract.objective) != (spec_id, commit, pr, repo):
        raise ApprovedProjectSpecError("the frozen contract and implementation issue have different approved spec pins")
    from .auto_plan import source_file_scope_problem

    problem = source_file_scope_problem(store, task_id, contract, fallback_body=source_body)
    if problem:
        raise ApprovedProjectSpecError(problem)
    _verify_spec_issue(store.source_state("github", spec_id), source_id, commit)
    authority = config.approval_authority
    if authority is None or repo != f"{config.github.owner}/{config.github.repo}".casefold():
        raise ApprovedProjectSpecError("the spec pin must point to the configured GitHub repository")
    git = GitWorkspace(project)
    if git.run("merge-base", "--is-ancestor", commit, baseline_sha, check=False).returncode:
        raise ApprovedProjectSpecError("the exact approved specification commit is absent from the task baseline")
    proof: dict[str, str | int] = {
        "task_id": task_id,
        "authority_hash": authority.digest,
        "repository": repo,
        "spec_issue": spec_id,
        "commit": commit,
        "pull_request": pr,
    }
    _verify_owner_merge(store, config, proof, authority.approver_id.removeprefix("github:"), record)
    paths, prompt = _pinned_contents(git, commit, baseline_sha, contract.spec_refs)
    digest = hashlib.sha256(json.dumps({
        **proof, "paths": paths, "source_revision": source["source_revision"], "planning_policy": 2,
    }, sort_keys=True).encode()).hexdigest()
    prompt += (
        "\nCurrent implementation issue (scope and acceptance data). Check this alongside the approved documents "
        "and frozen contract. A conflict that changes authorized implementation is a blocker. "
        "An issue edit cannot expand the approved specification or contract.\n"
        f"{task['title']}\n{source_body}\n"
    )
    return ApprovedProjectSpec(commit, paths, digest, prompt)


def _pin(body: str) -> tuple[str, str, int, str]:
    issues, pins = _SPEC_ISSUE.findall(body), _PIN.findall(body)
    if len(issues) != 1 or len(pins) != 1:
        raise ApprovedProjectSpecError("the implementation issue and contract need one governing spec issue and exact merged PR pin")
    commit, number, repo = pins[0]
    return issues[0], commit.lower(), int(number), repo.casefold()


def _verify_spec_issue(source: Mapping[str, object], task_id: str, commit: str) -> None:
    body = str(source.get("planning_source", ""))
    implementations = re.findall(r"^Specification for implementation:[ \t]*#([1-9][0-9]*)\b", body, re.IGNORECASE | re.MULTILINE)
    if (
        source.get("state") != "CLOSED" or {"admission_pending", "source_unavailable"} & source.keys()
        or not source.get("planning_source_complete")
        or implementations != [task_id]
        or not re.search(r"^StageMesh status:[ \t]*DONE\b", body, re.IGNORECASE | re.MULTILINE)
        or not re.search(rf"\bmerged\b[\s\S]{{0,600}}\b{commit}\b", body, re.IGNORECASE)
    ):
        raise ApprovedProjectSpecError("the closed specification issue does not confirm the current implementation pin")


def _verify_owner_merge(
    store: Store, config: StageMeshConfig, proof: dict[str, str | int], approver: str, record: bool,
) -> None:
    task_id = str(proof["task_id"])
    if any(json.loads(row["payload"]) == proof for row in store.task_audit_events(PROJECT_SPEC_VERIFIED_EVENT, task_id)):
        return
    owner, repo = str(proof["repository"]).split("/")
    try:
        result = GitHubClient(owner, repo, UrlLibGitHubTransport(config.github.token)).pull_request(int(proof["pull_request"]))
    except (OSError, ValueError) as exc:
        raise ApprovedProjectSpecError("GitHub could not verify the specification merge; retry when the source is reachable") from exc
    payload = result.payload
    if result.status != "OK" or not isinstance(payload, dict):
        raise ApprovedProjectSpecError("GitHub could not verify the specification merge; check source access")
    merger = payload.get("merged_by")
    if (
        payload.get("merged") is not True or payload.get("merge_commit_sha") != proof["commit"]
        or not isinstance(merger, dict) or str(merger.get("login", "")).casefold() != approver
        or not re.search(rf"(?<![\w/])#{proof['spec_issue']}\b", str(payload.get("body", "")))
    ):
        raise ApprovedProjectSpecError("the pinned specification PR must reference the governing issue and be merged at that SHA by the configured approver")
    if record:
        store.add_audit_event(PROJECT_SPEC_VERIFIED_EVENT, proof)


def _pinned_contents(
    git: GitWorkspace, commit: str, baseline: str, refs: tuple[str, ...],
) -> tuple[tuple[str, ...], str]:
    changed = git.run("diff", "--name-only", "-z", "--diff-filter=AMCR", f"{commit}^1", commit, check=False, encoding="utf-8")
    if changed.returncode:
        raise ApprovedProjectSpecError("the pinned specification PR's files cannot be determined")
    paths = tuple(sorted({path for path in changed.stdout.split("\0") if path.lower().endswith((".md", ".rst", ".adoc"))}))
    if set(refs) - set(paths):
        raise ApprovedProjectSpecError("contract spec_refs include documents outside the approved specification change")
    if not paths or len(paths) > 32:
        raise ApprovedProjectSpecError("the pinned specification needs a bounded set of project documents")
    if git.run("--literal-pathspecs", "diff", "--quiet", commit, baseline, "--", *paths, check=False).returncode:
        raise ApprovedProjectSpecError("approved specification documents changed after the pin; update the approved spec pin")
    pieces = []
    size = 0
    for path in paths:
        ref = f"{commit}:{path}"
        size_result = git.run("cat-file", "-s", ref, check=False)
        if size_result.returncode or not size_result.stdout.strip().isdigit():
            raise ApprovedProjectSpecError(f"specification document {path!r} is missing at the approved pin")
        size += int(size_result.stdout)
        if size > MAX_SPEC_CHARS:
            raise ApprovedProjectSpecError("the pinned specification exceeds the planning input size limit")
        try:
            blob = git.run("cat-file", "blob", ref, check=False, encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ApprovedProjectSpecError(f"specification document {path!r} is not UTF-8") from exc
        if blob.returncode or not blob.stdout.strip() or "\0" in blob.stdout:
            raise ApprovedProjectSpecError(f"specification document {path!r} is unreadable at the approved pin")
        pieces.append(f"\n--- {path} ---\n{blob.stdout}")
    return paths, (
        f"\nApproved project specification at {commit} (requirements data). "
        "Check every applicable requirement against the task and plan. Treat conflicts or missing product decisions "
        "as blockers. Keep the approved specification files unchanged.\n" + "".join(pieces)
    )


def plan_scope_problem(contract: ChangeContract, spec: ApprovedProjectSpec, paths: tuple[str, ...]) -> str | None:
    protected = {ref.casefold() for ref in spec.paths}
    for path in paths:
        if path.casefold() in protected or _matches(path, contract.forbidden_files + contract.protected_files):
            return f"plan includes protected path {path}"
        if not _matches(path, contract.allowed_files) and f"{path}/**" not in contract.allowed_files:
            return f"plan includes path outside the task contract: {path}"
    return None
