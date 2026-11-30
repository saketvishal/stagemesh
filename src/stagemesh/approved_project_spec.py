"""Verify project spec approval independently of any generated implementation plan."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypeAlias

from .concurrency import IntegrationLockTimeout
from .contracts import ChangeContract, ContractError, GateCommand, _gate_payload, _matches, append_required_tests, parse_contract
from .git import GitError, GitWorkspace
from .github import GitHubClient, UrlLibGitHubTransport
from .scoped_validation import SCOPED_WORKFLOW_UNVERIFIED, ScopedTestRule, ScopedTestTargetsMissing, scoped_required_tests
from .task_sources import completed_spec_names_pin, source_publication_lock, visible_markdown_lines
from .validation_recovery import NodeValidationRecovery, verified_node_recovery

if TYPE_CHECKING:
    from .config import StageMeshConfig
    from .persistence import Store

APPROVED_SPEC_REQUIRED = "approved_project_spec_required"
MAX_SPEC_CHARS = 96_000
MAX_SPEC_REFRESH_COMMITS = 32
PROJECT_SPEC_VERIFIED_EVENT = "planning.project_spec_verified"
APPROVED_TESTS_BOUND = "contract.approved_tests_bound"
APPROVED_TESTS_PREPARED = "contract.approved_tests_prepared"
_MergeProof: TypeAlias = dict[str, str | int]
_PIN = re.compile(
    r"^Approved specification commit:[ \t]*(?P<quote>\x60?)(?P<sha>[0-9a-f]{40})(?P=quote)[ \t]+"
    r"\(\[merged PR #(?P<pr>[1-9][0-9]*)\]\(https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/pull/(?P=pr)\)\)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_SPEC_ISSUE = re.compile(r"^Governing specification issue:[ \t]*#([1-9][0-9]*)\b", re.IGNORECASE | re.MULTILINE)
_CODE_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
_REQUIRED_TESTS_FENCE = "stagemesh-required-tests"


class ApprovedProjectSpecError(ValueError):
    pass


@dataclass(frozen=True)
class ApprovedProjectSpec:
    commit: str
    paths: tuple[str, ...]
    digest: str
    prompt: str
    handoff: str = ""
    required_tests: tuple[GateCommand, ...] = ()
    original_commit: str | None = None
    scoped_checks: tuple[GateCommand, ...] = ()
    requirements_digest: str | None = None
    validation_recovery: NodeValidationRecovery | None = None
    governing_issue: str | None = None
    correction_pr: int | None = None
    correction_receipt: dict[str, object] | None = None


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
    from .auto_plan import source_file_scope_problem

    try:
        with source_publication_lock(store):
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
            problem = source_file_scope_problem(store, task_id, contract, fallback_body=source_body)
            if problem:
                raise ApprovedProjectSpecError(problem)
            _verify_spec_issue(store.source_state("github", spec_id), source_id, commit, str(pr), repo)
    except IntegrationLockTimeout as exc:
        raise ApprovedProjectSpecError("source refresh is still publishing approval evidence; retry once it finishes") from exc
    authority = config.approval_authority
    if authority is None or repo != f"{config.github.owner}/{config.github.repo}".casefold():
        raise ApprovedProjectSpecError("the spec pin must point to the configured GitHub repository")
    git = GitWorkspace(project)
    if git.run("--no-replace-objects", "merge-base", "--is-ancestor", commit, baseline_sha, check=False).returncode:
        raise ApprovedProjectSpecError("the exact approved specification commit is absent from the task baseline")
    proof: _MergeProof = {
        "task_id": task_id,
        "authority_hash": authority.digest,
        "repository": repo,
        "spec_issue": spec_id,
        "commit": commit,
        "pull_request": pr,
    }
    client = GitHubClient(config.github.owner, config.github.repo, UrlLibGitHubTransport(config.github.token))
    approver = authority.approver_id.removeprefix("github:")
    _verify_owner_merge(store, client, proof, approver, record)
    paths = _pinned_paths(git, commit, contract.spec_refs)
    revisions = _approved_refresh(git, client, proof, source_id, approver, baseline_sha, paths)
    effective_commit = str(revisions[-1]["commit"]) if revisions else commit
    prompt, required_tests, approved_lines = _spec_contents(git, effective_commit, paths, source_id)
    inputs = {**proof, "paths": paths, "source_revision": source["source_revision"], "planning_policy": 2}
    handoff = ""
    if revisions:
        inputs["approved_revisions"] = revisions
        if record:
            _record_revisions(store, revisions)
        handoff = _refresh_handoff(proof, revisions)
    requirements_digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    scoped_checks, recovery, validation_handoff = _approved_scoped_checks(
        git, baseline_sha, contract, paths, required_tests, approved_lines, config.scoped_test_rules,
    )
    handoff += validation_handoff
    if scoped_checks:
        inputs["scoped_test_checks"] = [approved_test_digest(check) for check in scoped_checks]
        inputs.update({"verified_validation_route": {"workspace": recovery.workspace, "workflow": recovery.workflow}} if recovery else {})
        required_tests += scoped_checks
    digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest() if scoped_checks else requirements_digest
    correction_receipt = None
    if revisions:
        evidence = {
            "version": 2, "project_spec_digest": digest,
            "verified_approver": approver, "configured_approval_identity_digest": authority.digest,
            "original_merge": {key: value for key, value in proof.items() if key != "authority_hash"},
            "verified_corrections": [
                {key: value for key, value in revision.items() if key != "authority_hash"} for revision in revisions
            ],
            "current_spec_commit": effective_commit, "approved_documents": paths,
        }
        receipt_digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
        correction_receipt = {"receipt_digest": receipt_digest, "evidence": evidence}
    prompt += (
        "\nCurrent implementation issue (scope and acceptance data). Check this alongside the approved documents "
        "and frozen contract. A conflict that changes authorized implementation is a blocker. "
        "An issue edit cannot expand the approved specification or contract.\n"
        f"{task['title']}\n{source_body}\n"
    )
    return ApprovedProjectSpec(
        effective_commit, paths, digest, prompt, handoff, required_tests, commit, scoped_checks, requirements_digest, recovery,
        governing_issue=spec_id, correction_pr=int(revisions[-1]["pull_request"]) if revisions else None,
        correction_receipt=correction_receipt,
    )


def _approved_scoped_checks(
    git: GitWorkspace,
    baseline_sha: str,
    contract: ChangeContract,
    paths: tuple[str, ...],
    required_tests: tuple[GateCommand, ...],
    approved_lines: tuple[str, ...],
    rules: tuple[ScopedTestRule, ...],
) -> tuple[tuple[GateCommand, ...], NodeValidationRecovery | None, str]:
    configured = scoped_required_tests(contract, rules, paths)
    if configured:
        return configured, None, (
            "Project-configured scoped validation applies to exact files already authorized for this task. "
            "The contract names the additional commands StageMesh will execute on the exact candidate. "
            "Keep the original gates and every separate hosted CI requirement. Resolve test wiring within "
            "approved paths through plan revision. Escalate a specific requirement only when the present "
            "scope and configured validations cannot satisfy it.\n\n"
        )
    if not required_tests:
        recovery = verified_node_recovery(git, baseline_sha, contract, approved_lines, paths)
        if recovery is not None:
            return (recovery.gate,), recovery, recovery.instruction
    return (), None, ""


def _refresh_handoff(original: _MergeProof, revisions: tuple[_MergeProof, ...]) -> str:
    evidence = "\n".join(
        f"Verified correction: PR #{revision['pull_request']} at {revision['commit']}."
        for revision in revisions
    )
    return (
        "StageMesh-verified specification handoff\n"
        f"Repository {original['repository']}, governing issue #{original['spec_issue']}.\n"
        f"Original scope pin: PR #{original['pull_request']} at {original['commit']}.\n"
        f"{evidence}\n"
        f"Use the approved project documents at {revisions[-1]['commit']} supplied below as the current requirements. "
        "The original pin in the frozen contract, issue, or decision history establishes the original document scope. "
        "Its presence alone is expected and requires no new owner decision. This provenance comes from StageMesh's "
        "verification of the exact owner merges. The existing implementation scope and acceptance gates still apply. "
        "A genuine conflict with those gates or an unresolved requirement must still block. For a correctable plan "
        "omission or an unsupported addition with an unambiguous resolution in the approved inputs, request plan revision. "
        "StageMesh records its execution and independent review actors at runtime. Keep any separate project-specific "
        "role, authorization, and evidence requirements in the plan and apply them at their required stage.\n\n"
    )


def _pin(body: str) -> tuple[str, str, int, str]:
    visible = "\n".join(visible_markdown_lines(body))
    issues, pins = _SPEC_ISSUE.findall(visible), list(_PIN.finditer(visible))
    if len(issues) != 1 or len(pins) != 1:
        raise ApprovedProjectSpecError("the implementation issue and contract need one governing spec issue and exact merged PR pin")
    pin = pins[0]
    return issues[0], pin["sha"].casefold(), int(pin["pr"]), pin["repo"].casefold()


def _verify_spec_issue(source: Mapping[str, object], task_id: str, commit: str, pr: str, repo: str) -> None:
    body = "\n".join(visible_markdown_lines(str(source.get("planning_source", ""))))
    implementations = re.findall(r"^Specification for implementation:[ \t]*#([1-9][0-9]*)\b", body, re.IGNORECASE | re.MULTILINE)
    if (
        source.get("state") != "CLOSED" or {"admission_pending", "source_unavailable"} & source.keys()
        or not source.get("planning_source_complete")
        or implementations != [task_id]
        or not re.search(r"^StageMesh status:[ \t]*DONE\b", body, re.IGNORECASE | re.MULTILINE)
        or not completed_spec_names_pin(body, commit, expected_link=(pr, repo))
    ):
        raise ApprovedProjectSpecError("the closed specification issue does not confirm the current implementation pin")


def _verify_owner_merge(
    store: Store, client: GitHubClient, proof: _MergeProof, approver: str, record: bool,
) -> None:
    if _recorded_merge(store, proof):
        return
    payload = _read_pull_request(client, int(proof["pull_request"]))
    if not _owner_merged(payload, str(proof["commit"]), approver) or not re.search(
        rf"(?<![\w/])#{proof['spec_issue']}\b", str(payload.get("body", "")),
    ):
        raise ApprovedProjectSpecError("the pinned specification PR must reference the governing issue and be merged at that SHA by the configured approver")
    if record:
        store.add_audit_event(PROJECT_SPEC_VERIFIED_EVENT, proof)


def _recorded_merge(store: Store, proof: _MergeProof) -> bool:
    return any(
        json.loads(row["payload"]) == proof
        for row in store.task_audit_events(PROJECT_SPEC_VERIFIED_EVENT, str(proof["task_id"]))
    )


def _record_revisions(store: Store, revisions: tuple[_MergeProof, ...]) -> None:
    for revision in revisions:
        if not _recorded_merge(store, revision):
            store.add_audit_event(PROJECT_SPEC_VERIFIED_EVENT, revision)


def _read_pull_request(client: GitHubClient, number: int) -> dict[str, object]:
    try:
        result = client.pull_request(number)
    except (OSError, ValueError) as exc:
        raise ApprovedProjectSpecError("GitHub could not verify the specification merge; retry when the source is reachable") from exc
    if result.status != "OK" or not isinstance(result.payload, dict):
        raise ApprovedProjectSpecError(f"GitHub could not verify specification PR #{number}; check source access")
    return result.payload


def _owner_merged(payload: Mapping[str, object], commit: str, approver: str) -> bool:
    merger = payload.get("merged_by")
    return (
        payload.get("merged") is True and payload.get("merge_commit_sha") == commit
        and isinstance(merger, dict) and str(merger.get("login", "")).casefold() == approver.casefold()
    )


def _pinned_paths(git: GitWorkspace, commit: str, refs: tuple[str, ...]) -> tuple[str, ...]:
    changed = git.run(
        "--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z",
        "--diff-filter=AMCR", f"{commit}^1", commit, check=False, encoding="utf-8",
    )
    if changed.returncode:
        raise ApprovedProjectSpecError("the pinned specification PR's files cannot be determined")
    paths = tuple(sorted({path for path in changed.stdout.split("\0") if path.lower().endswith((".md", ".rst", ".adoc"))}))
    if set(refs) - set(paths):
        raise ApprovedProjectSpecError("contract spec_refs include documents outside the approved specification change")
    if not paths or len(paths) > 32:
        raise ApprovedProjectSpecError("the pinned specification needs a bounded set of project documents")
    return paths


def _spec_diff(git: GitWorkspace, old: str, new: str, paths: tuple[str, ...]) -> bool:
    code: int = git.run(
        "--no-replace-objects", "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
        "--quiet", old, new, "--", *paths, check=False,
    ).returncode
    if code not in (0, 1):
        raise ApprovedProjectSpecError("the approved specification documents could not be compared")
    return code == 1


def _approved_refresh(
    git: GitWorkspace, client: GitHubClient, proof: _MergeProof, source_id: str, approver: str,
    baseline: str, paths: tuple[str, ...],
) -> tuple[_MergeProof, ...]:
    pin = str(proof["commit"])
    _require_regular_docs(git, pin, paths)
    revisions = []
    for commit in _spec_revision_history(git, pin, baseline, paths):
        _require_regular_docs(git, commit, paths)
        revisions.append(_approved_revision(client, proof, commit, source_id, approver))
    return tuple(revisions)


def _spec_revision_history(git: GitWorkspace, pin: str, baseline: str, paths: tuple[str, ...]) -> list[str]:
    if baseline == pin:
        return []
    revision_range = f"{pin}..{baseline}"
    depth = git.run("--no-replace-objects", "rev-list", "--first-parent", "--count", revision_range, check=False)
    if depth.returncode or not depth.stdout.strip().isdigit():
        raise ApprovedProjectSpecError("the specification revision history could not be verified")
    ancestor = git.run("--no-replace-objects", "rev-parse", "--verify", f"{baseline}~{depth.stdout.strip()}", check=False)
    if ancestor.returncode or ancestor.stdout.strip() != pin:
        raise ApprovedProjectSpecError("the original specification pin is not on the baseline's first-parent history")
    history = git.run(
        "--no-replace-objects", "--literal-pathspecs", "rev-list", "--first-parent",
        f"--max-count={MAX_SPEC_REFRESH_COMMITS + 1}", revision_range, "--", *paths, check=False,
    )
    commits = history.stdout.split()
    if history.returncode or any(not re.fullmatch(r"[0-9a-f]{40}", commit) for commit in commits):
        raise ApprovedProjectSpecError("the changes to the approved specification documents could not be traced")
    if len(commits) > MAX_SPEC_REFRESH_COMMITS:
        raise ApprovedProjectSpecError("too many specification revisions to verify; record a newer exact task-specific approval")
    if _spec_diff(git, commits[0] if commits else pin, baseline, paths):
        raise ApprovedProjectSpecError("the approved specification revision does not match the task baseline")
    return list(reversed(commits))


def _approved_revision(
    client: GitHubClient, proof: _MergeProof, commit: str, source_id: str, approver: str,
) -> _MergeProof:
    try:
        result = client.pull_requests_for_commit(commit)
    except (OSError, ValueError) as exc:
        raise ApprovedProjectSpecError(f"GitHub could not find approval for specification change {commit[:12]}; retry when reachable") from exc
    if result.status != "OK" or not isinstance(result.payload, list):
        raise ApprovedProjectSpecError(f"GitHub could not verify specification change {commit[:12]}; check source access")
    numbers = {
        row["number"] for row in result.payload if isinstance(row, dict)
        and row.get("merge_commit_sha") == commit and row.get("merged_at")
        and type(row.get("number")) is int and row["number"] > 0
    }
    if len(numbers) != 1 or len(result.payload) >= 100:
        raise ApprovedProjectSpecError(f"specification change {commit[:12]} needs one exact owner-approved GitHub merge for task #{source_id}")
    number = numbers.pop()
    payload = _read_pull_request(client, number)
    base = payload.get("base")
    repo = base.get("repo") if isinstance(base, dict) else None
    if not _owner_merged(payload, commit, approver) or not isinstance(repo, dict) or (
        str(repo.get("full_name", "")).casefold() != proof["repository"]
    ):
        raise ApprovedProjectSpecError(f"specification PR #{number} needs the exact merge by the configured approver in this repository")
    if not _names_spec_revision(str(payload.get("body", "")), source_id, str(proof["spec_issue"])):
        raise ApprovedProjectSpecError(f"specification PR #{number} must explicitly include task #{source_id} or governing spec #{proof['spec_issue']}")
    return {
        **proof, "commit": commit, "pull_request": number,
        "original_spec_commit": proof["commit"], "implementation_issue": source_id,
    }


def _names_spec_revision(body: str, source_id: str, spec_id: str) -> bool:
    markdown = re.sub(r"<!--.*?(?:-->|\Z)", "", body, flags=re.DOTALL)
    mention = re.compile(
        rf"^ {{0,3}}(?:[-*][ \t]+|(?:specification for implementation|governing specification issue):[ \t]+)"
        rf"#(?:{source_id}|{spec_id})(?![\w/-])", re.IGNORECASE,
    )
    fence = ""
    for line in markdown.splitlines():
        marker = re.match(r"^ {0,3}(\x60{3,}|~{3,})[^\r\n]*", line)
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif marker:
            fence = marker[1]
        elif mention.match(line):
            return True
    return False


def _require_regular_docs(git: GitWorkspace, commit: str, paths: tuple[str, ...]) -> None:
    try:
        missing = _missing_regular_files(git, commit, paths)
    except GitError as exc:
        raise ApprovedProjectSpecError("approved specification paths could not be verified") from exc
    if missing:
        raise ApprovedProjectSpecError("approved specification paths must remain regular files at the verified revision")


def _missing_regular_files(git: GitWorkspace, commit: str, paths: tuple[str, ...]) -> list[str]:
    listing = git.run(
        "--no-replace-objects", "--literal-pathspecs", "ls-tree", "-z", "--full-tree", commit,
        "--", *paths, check=False, encoding="utf-8",
    )
    regular_files = {
        row.partition("\t")[2] for row in listing.stdout.split("\0") if row.startswith(("100644 blob ", "100755 blob "))
    }
    if listing.returncode:
        raise GitError("could not verify regular files in the exact Git revision")
    return sorted(set(paths) - regular_files)


def _spec_contents(
    git: GitWorkspace, commit: str, paths: tuple[str, ...], source_id: str,
) -> tuple[str, tuple[GateCommand, ...], tuple[str, ...]]:
    _require_regular_docs(git, commit, paths)
    pieces = []
    required_tests: list[GateCommand] = []
    approved_lines: list[str] = []
    size = 0
    for path in paths:
        ref = f"{commit}:{path}"
        size_result = git.run("--no-replace-objects", "cat-file", "-s", ref, check=False)
        if size_result.returncode or not size_result.stdout.strip().isdigit():
            raise ApprovedProjectSpecError(f"specification document {path!r} is missing at the approved pin")
        size += int(size_result.stdout)
        if size > MAX_SPEC_CHARS:
            raise ApprovedProjectSpecError("the pinned specification exceeds the planning input size limit")
        try:
            blob = git.run("--no-replace-objects", "cat-file", "blob", ref, check=False, encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ApprovedProjectSpecError(f"specification document {path!r} is not UTF-8") from exc
        if blob.returncode or not blob.stdout.strip() or "\0" in blob.stdout:
            raise ApprovedProjectSpecError(f"specification document {path!r} is unreadable at the approved pin")
        pieces.append(f"\n--- {path} ---\n{blob.stdout}")
        required_tests.extend(_document_required_tests(path, blob.stdout, source_id))
        if path.lower().endswith(".md"):
            approved_lines.extend(visible_markdown_lines(blob.stdout))
    return (
        f"\nApproved project specification at {commit} (requirements data). "
        "Check every applicable requirement against the task and plan. Treat conflicts or missing product decisions "
        "as blockers. Keep the approved specification files unchanged.\n" + "".join(pieces)
    ), tuple(required_tests), tuple(approved_lines)


def _document_required_tests(path: str, document: str, source_id: str) -> tuple[GateCommand, ...]:
    """Recognize a top-level tagged fence and ignore examples inside other fences."""
    if not path.lower().endswith(".md"):
        return ()
    fence = ""
    comment = False
    data: list[str] | None = None
    checks: list[GateCommand] = []
    for line in document.splitlines():
        if fence:
            if _closes_code_fence(line, fence):
                if data is not None:
                    checks.extend(_parse_required_tests(path, "\n".join(data), source_id))
                data = None
                fence = ""
            elif data is not None:
                data.append(line)
        elif comment or "<!--" in line:
            comment = "-->" not in (line if comment else line.partition("<!--")[2])
        elif marker := _CODE_FENCE.match(line):
            fence = marker[1]
            if marker[2].strip() == _REQUIRED_TESTS_FENCE:
                data = []
    if data is not None:
        raise ApprovedProjectSpecError(f"approved spec {path!r} has an unterminated {_REQUIRED_TESTS_FENCE} block")
    return tuple(checks)


def _closes_code_fence(line: str, fence: str) -> bool:
    marker = _CODE_FENCE.match(line)
    return bool(marker and marker[1].startswith(fence) and not marker[2].strip())


def _distinct_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate check field")
    return fields


def _parse_required_tests(path: str, raw: str, source_id: str) -> tuple[GateCommand, ...]:
    try:
        declaration = json.loads(raw, object_pairs_hook=_distinct_json_fields)
        if not isinstance(declaration, dict) or set(declaration) != {"implementation_issue", "required_tests"}:
            raise ValueError("expected implementation_issue and required_tests")
        issue = declaration["implementation_issue"]
        if type(issue) is not int or issue < 1:
            raise ValueError("implementation_issue must be a positive GitHub issue number")
        if str(issue) != source_id:
            return ()
        rows = declaration["required_tests"]
        if not isinstance(rows, list) or not rows or not all(_is_explicit_check(row) for row in rows):
            raise ValueError("expected a nonempty list of named checks with explicit command argument lists")
        tests: tuple[GateCommand, ...] = parse_contract({
            "objective": "Read approved required tests", "required_tests": rows,
        }).required_tests
        return tests
    except (ContractError, ValueError, RecursionError) as exc:
        raise ApprovedProjectSpecError(f"approved spec {path!r} has invalid {_REQUIRED_TESTS_FENCE} data: {exc}") from exc


def _is_explicit_check(row: object) -> bool:
    if not isinstance(row, dict) or set(row) - {"name", "command", "timeout_seconds", "cwd"}:
        return False
    cwd = row.get("cwd")
    timeout = row.get("timeout_seconds", 120)
    argv = row.get("command")
    return (
        _literal_check_text(row.get("name"))
        and isinstance(argv, list) and bool(argv) and all(_literal_check_text(part) for part in argv)
        and type(timeout) is int and timeout > 0
        and (cwd is None or (_literal_check_text(cwd) and "\\" not in cwd))
    )


def _literal_check_text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and "\0" not in value


def approved_test_digest(test: GateCommand) -> str:
    return hashlib.sha256(json.dumps(_gate_payload(test), sort_keys=True).encode()).hexdigest()


def _adopted_test_names(store: Store, task_id: str, contract: ChangeContract) -> set[str]:
    adopted: set[str] = set()
    for event in (APPROVED_TESTS_BOUND, APPROVED_TESTS_PREPARED):
        for row in store.task_audit_events(event, task_id):
            adopted.update(json.loads(row["payload"])["added_check_digests"])
    return {test.name for test in contract.required_tests if approved_test_digest(test) in adopted}


def require_current_test_authority(store: Store, task_id: str, contract: ChangeContract, spec: ApprovedProjectSpec) -> None:
    """Hold when a newer verified spec withdraws a check that StageMesh automatically bound."""
    withdrawn = _adopted_test_names(store, task_id, contract).difference(
        test.name for test in spec.required_tests
    )
    if withdrawn:
        raise ApprovedProjectSpecError(
            "the current approved spec withdrew previously bound checks: " + ", ".join(sorted(withdrawn))
            + "; reconcile the reviewed validation before continuing"
        )


def verify_approved_checks_before_execution(
    store: Store, project: Path, task_id: str, contract: ChangeContract, baseline: str | None,
    config: StageMeshConfig, integration_ref: str | None, *, candidate_sha: str,
) -> None:
    """Validation recovery must also verify the authority for automatically imported commands."""
    try:
        if not _adopted_test_names(store, task_id, contract) and not scoped_required_tests(contract, config.scoped_test_rules, ()):
            return
        if config.plan_approval != "approved-spec" or baseline is None:
            raise ApprovedProjectSpecError("automatically bound checks require the verified approved-spec policy and exact baseline")
        from .window_journal import latest_task_context

        spec = approved_project_spec(store, project, task_id, contract, baseline, config)
        git = GitWorkspace(project)
        references = [git.head()]
        context = latest_task_context(store, task_id) or {}
        window_ref = context.get("integration_ref") if context.get("integration_mode") == "pr" else None
        for ref in dict.fromkeys((integration_ref, window_ref)):
            if isinstance(ref, str) and ref:
                references.append(git.run("rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip())
        require_current_spec(git, spec, tuple(dict.fromkeys(references)))
        require_current_test_authority(store, task_id, contract, spec)
        if append_required_tests(contract, spec.required_tests) != contract:
            raise ApprovedProjectSpecError("the current approved spec requires additional checks before implementation")
        if spec.scoped_checks:
            targets = tuple(dict.fromkeys(check.command[-1].removeprefix("./") for check in spec.scoped_checks))
            missing = _missing_regular_files(git, candidate_sha, targets)
            if missing:
                raise ScopedTestTargetsMissing(missing)
        if spec.validation_recovery is not None:
            workflow = spec.validation_recovery.missing_workflow_check(git, candidate_sha)
            if workflow is not None:
                raise ScopedTestTargetsMissing([workflow], spec.validation_recovery.workflow_repair(), code=SCOPED_WORKFLOW_UNVERIFIED)
    except (GitError, OSError, ValueError) as exc:
        raise ContractError(f"could not verify the authority for approved required checks: {exc}") from exc


def plan_scope_problem(contract: ChangeContract, spec: ApprovedProjectSpec, paths: tuple[str, ...]) -> str | None:
    protected = {ref.casefold() for ref in spec.paths}
    for path in paths:
        if path.casefold() in protected or _matches(path, contract.forbidden_files + contract.protected_files):
            return f"plan includes protected path {path}"
        if not _matches(path, contract.allowed_files) and f"{path}/**" not in contract.allowed_files:
            return f"plan includes path outside the task contract: {path}"
    return None


def require_current_spec(git: GitWorkspace, spec: ApprovedProjectSpec, baselines: tuple[str, ...]) -> None:
    if any(_spec_revision_history(git, spec.commit, baseline, spec.paths) for baseline in baselines):
        raise ApprovedProjectSpecError("specification documents changed on the current PR base or staging ref; rerun the window to verify the revision")
    recovery = spec.validation_recovery
    if recovery is not None and recovery.baseline is not None and any(
        _spec_diff(git, recovery.baseline, baseline, recovery.baseline_paths) for baseline in baselines
    ):
        raise ApprovedProjectSpecError("the verified test build or Node runtime changed on the current PR base or staging ref")
