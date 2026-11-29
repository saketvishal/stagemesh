"""Proof of an additive native Node check from approved scope and immutable Git inputs."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .contracts import ChangeContract, GateCommand, _matches
from .git import GitError, GitWorkspace

_SAFE_PATH = re.compile(r"[A-Za-z0-9_./-]+")
_NODE_TEST = re.compile(r"(?P<path>[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*\.test\.(?:[cm]?js|ts))")
_NATIVE_REQUIREMENT = re.compile(
    r"^(?:[-*]\s+(?:\[[ xX]\]\s+)?)?(?:[\w-]+:\s+)?"
    r"(?:Run|Verify [^.!?;]{1,300} and run) \x60node --test (?P<path>[^ \x60]+)\x60"
    r" on the (?:explicit |exact )?candidate(?: checkout)?\.(?:\s|$)",
    re.IGNORECASE,
)
_SCOPED_EVIDENCE = re.compile(
    r"^(?:[-*]\s+(?:\[[ xX]\]\s+)?)?Record scoped test evidence(?: and internal acceptance)?\.(?:\s|$)", re.IGNORECASE,
)
_CANDIDATE_CHECK = re.compile(
    r"^(?:[-*]\s+(?:\[[ xX]\]\s+)?)?(?:[\w-]+:\s+)?"
    r"(?:Run |Trace implementation to the exact approved spec pin, verify the allowed-path diff, "
    r"and run strict OpenSpec validation and )\x60npm run check\x60 on the (?:exact )?candidate\.(?:\s|$)",
    re.IGNORECASE,
)
_WORKFLOW = re.compile(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml")
_CI_WIRING = re.compile(
    r"Decide how the focused test suite \((?P<target>[^()]+)\) is wired into the actual CI gate given "
    r"package\.json is out of scope, so the contract's required_tests entry \('npm run check'\) genuinely covers the new evidence\.?",
    re.IGNORECASE,
)
_RUNNER = re.compile(
    r"Which concrete toolchain executes (?P<target>[^ ()]+) \(node --test against tsc-built dist, a TS loader, "
    r"or another runner\), since no test framework or script currently exists in (?P<package>[^ ,]+) and the plan does not pin one\.?",
    re.IGNORECASE,
)
_MANIFEST = re.compile(
    r"Whether (?P<manifest>[^ ()]+/package\.json) \(and/or root package\.json\) needs a scope revision to in-scope allowed_files "
    r"so the new test file can be wired into an automated gate \(npm run check / npm test\), or whether manual, "
    r"unenforced evidence is acceptable for this task's [A-Za-z0-9/-]+ acceptance\.?",
    re.IGNORECASE,
)
_YAML_SCALAR = re.compile(r":\s*[|>][-+1-9]*\s*(?:#.*)?$")
_YAML_KEY = re.compile(r"(?P<key>[\w-]+)\s*:(?:\s+(?P<value>.*))?$")
_WORKFLOW_OVERRIDES = {"if", "continue-on-error", "working-directory", "defaults", "needs", "env", "shell", "container"}
_EXACT_PR_HEAD = "${{ github.event.pull_request.head.sha }}"
_PR_JOB_CONDITIONS = ("github.event_name == 'pull_request'", "${{ github.event_name == 'pull_request' }}")
_ACTION_REF = r"(?:v\d+(?:\.\d+){0,2}|[a-f0-9]{40})"
_WORKSPACE_NAME = re.compile(r"(?:@[a-z0-9_.-]+/)?[a-z0-9_.-]+")
_MAX_METADATA_BYTES = 64 * 1024
RECOVERY_GATE_PREFIX = "recovery:node-test:"
# The runner owns these events. Subprocess stdout and stderr never become evidence.
_NODE_REPORTER = b"""
export default async function* report(events) {
  let named = 0;
  const failures = [];
  for await (const { type, data } of events) {
    if (type === 'test:pass' && data.details?.type === 'test' && !data.skip && !data.todo) {
      const name = data.name.replaceAll('\\\\', '/').replace(/^\\.\\//, '');
      const file = data.file?.replaceAll('\\\\', '/');
      if (file && file !== name && !file.endsWith('/' + name)) named++;
    }
    if (type === 'test:fail' && failures.length < 8) {
      failures.push(String(data.details?.error?.message || data.name).slice(0, 300));
    }
    if (type === 'test:summary' && !data.file) {
      yield JSON.stringify({evidence: 'stagemesh-node-v1', named, ...data.counts, failures}) + '\\n';
    }
  }
}
"""
_NODE_REPORTER_ARG = "--test-reporter=data:text/javascript;base64," + base64.b64encode(_NODE_REPORTER).decode("ascii")
_NODE_REPORTER_DIGEST = hashlib.sha256(_NODE_REPORTER).hexdigest()


@dataclass(frozen=True)
class NodeValidationRecovery:
    target: str
    workflow: str | None = None
    workspace: str | None = None
    baseline_paths: tuple[str, ...] = ()
    baseline: str | None = None

    @property
    def gate(self) -> GateCommand:
        return GateCommand(f"{RECOVERY_GATE_PREFIX}{self.target}", ["node", "--test", self.target], 180)

    @property
    def instruction(self) -> str:
        if self.workflow is not None:
            detail = (
                f"The approved specification names the focused command as a separate candidate check.\n"
                f"{self.workflow_repair()}\n"
                "Passing the local command does not supply the hosted result."
            )
        else:
            detail = (
                f"The approved specification requires scoped evidence. The existing root npm run check already "
                f"builds {self.workspace} in this candidate checkout. The pinned Node 24 runtime can execute the "
                "separate test against the built package. Use native node:test with erasable TypeScript syntax "
                "and import the compiled JavaScript. Keep the existing check and all required test evidence."
            )
        return f"Verified additive validation: node --test {self.target}. {detail}\n\n"

    def workflow_repair(self) -> str:
        """Describe the same exact workflow shape that candidate validation accepts."""
        return (
            f"Use one dedicated job under jobs in {self.workflow}. Its first three steps must be exact PR-head checkout, "
            "Node 24 setup, and the direct test command in that order. Put any setup scripts or wrapped evidence commands "
            "after the direct check or keep them in separate jobs. Preserve the existing aggregate gate, merge-preview "
            "evidence, required discovery, and independent hosted verification. Example:\n"
            "  stagemesh-focused-test:\n"
            "    if: github.event_name == 'pull_request'\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "        with:\n"
            "          ref: ${{ github.event.pull_request.head.sha }}\n"
            "      - uses: actions/setup-node@v4\n"
            "        with:\n"
            "          node-version: 24\n"
            f"      - run: node --test {self.target}"
        )

    def answers(self, question: str) -> bool:
        if self.workflow is not None:
            match = _CI_WIRING.fullmatch(question)
            return match is not None and match["target"] == self.target
        match = _RUNNER.fullmatch(question)
        if match is not None:
            return match["target"] == PurePosixPath(self.target).name and match["package"] == self.workspace
        match = _MANIFEST.fullmatch(question)
        return match is not None and match["manifest"] == f"{self.workspace}/package.json"

    def missing_workflow_check(self, git: GitWorkspace, candidate: str) -> str | None:
        if self.workflow is None:
            return None
        body = _file(git, candidate, self.workflow)
        return None if _workflow_runs(body, f"node --test {self.target}", exact_pr_head=True) else self.workflow


def verified_node_recovery(
    git: GitWorkspace, baseline: str, contract: ChangeContract, approved_lines: tuple[str, ...],
    spec_paths: tuple[str, ...],
) -> NodeValidationRecovery | None:
    """Recognize only supported checks with evidence that no new scope or policy is needed."""
    if not contract.explicit or any(not _literal_path(path) for path in contract.allowed_files):
        return None
    if not any(gate.command == ["npm", "run", "check"] and gate.cwd in (None, ".") for gate in contract.required_tests):
        return None
    blocked = contract.forbidden_files + contract.protected_files + contract.exclusions + spec_paths
    operations = dict(contract.scope_file_operations)
    scope = tuple(path for path in contract.allowed_files if not _matches(path, blocked) and operations.get(path) != "delete")
    targets = [path for path in scope if _NODE_TEST.fullmatch(path)]
    if len(targets) != 1:
        return None
    target = targets[0]
    if any((match := _NATIVE_REQUIREMENT.match(line)) is not None and match["path"] == target for line in approved_lines):
        workflows = [path for path in scope if _WORKFLOW.fullmatch(path) and operations.get(path) in (None, "modify")]
        if len(workflows) == 1 and "package.json" not in scope:
            return NodeValidationRecovery(target, workflow=workflows[0])
        return None
    if not target.endswith(".ts") or not any(_SCOPED_EVIDENCE.match(line) for line in approved_lines):
        return None
    if not any(_CANDIDATE_CHECK.match(line) for line in approved_lines):
        return None
    return _workspace_recovery(git, baseline, target, scope)


def _workspace_recovery(
    git: GitWorkspace, baseline: str, target: str, scope: tuple[str, ...],
) -> NodeValidationRecovery | None:
    path = PurePosixPath(target)
    if len(path.parts) < 3 or path.parent.name not in {"test", "tests"}:
        return None
    workspace = str(path.parent.parent)
    paths = ("package.json", f"{workspace}/package.json", f"{workspace}/tsconfig.json")
    if any(item in scope for item in paths):
        return None
    root, package, config = (_json_file(git, baseline, name) for name in paths)
    if not _workspace_build_exists(root, package, config, workspace):
        return None
    # Consider only a checked-in pin in the workflow that runs the same aggregate command.
    pin = _node_pin_workflow(git, baseline)
    if pin is None or pin in scope:
        return None
    return NodeValidationRecovery(target, workspace=workspace, baseline_paths=(*paths, pin), baseline=baseline)


def _workspace_build_exists(root: dict[str, object], package: dict[str, object], config: dict[str, object], workspace: str) -> bool:
    workspaces, name = root.get("workspaces"), package.get("name")
    if not isinstance(workspaces, list) or not any(isinstance(pattern, str) and _matches(workspace, (pattern,)) for pattern in workspaces):
        return False
    if not isinstance(name, str) or not _WORKSPACE_NAME.fullmatch(name) or package.get("type") != "module":
        return False
    root_scripts, scripts, options = root.get("scripts"), package.get("scripts"), config.get("compilerOptions")
    if not isinstance(root_scripts, dict) or not isinstance(scripts, dict) or not isinstance(options, dict):
        return False
    check, build = root_scripts.get("check"), root_scripts.get("build")
    return (
        isinstance(check, str) and check.split("&&")[-1].strip() == "npm run build"
        and isinstance(build, str) and f"npm run build --workspace {name}" in {part.strip() for part in build.split("&&")}
        and scripts.get("build") == "tsc -p tsconfig.json"
        and isinstance(options.get("outDir"), str) and _literal_path(options["outDir"])
    )


def _node_pin_workflow(git: GitWorkspace, baseline: str) -> str | None:
    result = git.run("--no-replace-objects", "ls-tree", "-r", "-z", "--name-only", baseline, "--", ".github/workflows", check=False)
    listed_paths: str = result.stdout
    workflows = [path for path in listed_paths.split("\0") if _WORKFLOW.fullmatch(path)]
    if result.returncode or len(workflows) > 16:
        return None
    for path in sorted(workflows):
        if _workflow_runs(_file(git, baseline, path), "npm run check", exact_pr_head=False):
            return path
    return None


def _workflow_runs(body: str, command: str, *, exact_pr_head: bool) -> bool:
    """Read the plain block mappings needed to prove a direct, unconditional workflow step."""
    root = _yaml_blocks(_workflow_fields(body).splitlines())
    if root is None or {"defaults", "env"} & root.keys() or "jobs" not in root:
        return False
    trigger, events = root.get("on", ("", []))
    event_fields = _yaml_blocks(events)
    if exact_pr_head and trigger != "pull_request" and (event_fields is None or event_fields.get("pull_request") != ("", [])):
        return False
    jobs = _yaml_blocks(root["jobs"][1]) or {}
    return any(_job_runs(lines, command, exact_pr_head=exact_pr_head) for _, lines in jobs.values())


def _job_runs(lines: list[str], command: str, *, exact_pr_head: bool) -> bool:
    fields = _yaml_blocks(lines)
    if fields is None or not {"steps", "runs-on"} <= fields.keys():
        return False
    condition = fields.get("if")
    if exact_pr_head and condition is not None and condition[0] in _PR_JOB_CONDITIONS and not condition[1]:
        fields = {key: value for key, value in fields.items() if key != "if"}
    if _WORKFLOW_OVERRIDES & fields.keys():
        return False
    if exact_pr_head:
        return _exact_pr_steps(fields["steps"][1], command)
    node_ready = False
    for step in _workflow_steps(fields["steps"][1]):
        if _uses(step, "setup-node"):
            node_ready = _node_24(step)
        elif step.get("run") == (command, []) and node_ready and "uses" not in step:
            return True
        elif step.get("run") != ("npm ci", []) or "uses" in step:
            node_ready = False
    return False


def _exact_pr_steps(lines: list[str], command: str) -> bool:
    steps = _workflow_steps(lines, limit=3)
    if len(steps) != 3:
        return False
    checkout, node, test = steps
    options = _yaml_blocks(checkout.get("with", ("", []))[1]) or {}
    return (
        _uses(checkout, "checkout")
        and options.get("ref") == (_EXACT_PR_HEAD, [])
        and not {"path", "repository"} & options.keys()
        and _uses(node, "setup-node") and _node_24(node)
        and "uses" not in test and test.get("run") == (command, [])
    )


def _workflow_steps(lines: list[str], *, limit: int | None = None) -> list[dict[str, tuple[str, list[str]]]]:
    steps = []
    for line, children in _yaml_siblings(lines)[:limit]:
        if not line.startswith("- "):
            return []
        fields = _yaml_blocks([line[2:], *(child[2:] for child in children)])
        if fields is None or _WORKFLOW_OVERRIDES & fields.keys():
            return []
        steps.append(fields)
    return steps


def _uses(step: dict[str, tuple[str, list[str]]], action: str) -> bool:
    ref, children = step.get("uses", ("", []))
    return not children and "run" not in step and bool(re.fullmatch(rf"actions/{action}@{_ACTION_REF}", ref))


def _node_24(step: dict[str, tuple[str, list[str]]]) -> bool:
    options = _yaml_blocks(step.get("with", ("", []))[1]) or {}
    version, children = options.get("node-version", ("", []))
    return not children and bool(re.fullmatch(r"24(?:\.\d+\.\d+)?", version))


def _yaml_blocks(lines: list[str]) -> dict[str, tuple[str, list[str]]] | None:
    entries: dict[str, tuple[str, list[str]]] = {}
    for line, children in _yaml_siblings(lines):
        match = _YAML_KEY.fullmatch(line)
        if match is None or match["key"] in entries:
            return None
        value = (match["value"] or "").split(" #", 1)[0].strip()
        if value[:1] in {"'", '"'} and value[-1:] == value[:1]:
            value = value[1:-1]
        entries[match["key"]] = (value, children)
    return entries


def _yaml_siblings(lines: list[str]) -> list[tuple[str, list[str]]]:
    if not lines:
        return []
    indent = len(lines[0]) - len(lines[0].lstrip(" "))
    siblings: list[tuple[str, list[str]]] = []
    for line in lines:
        depth = len(line) - len(line.lstrip(" "))
        if depth == indent:
            siblings.append((line[indent:], []))
        elif depth > indent and siblings:
            siblings[-1][1].append(line[indent:])
        else:
            return []
    return siblings


def _workflow_fields(body: str) -> str:
    """Ignore shell scripts and other YAML block scalar contents in literal checks."""
    fields = []
    scalar_indent: int | None = None
    for line in body.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if scalar_indent is not None and (not line.strip() or indent > scalar_indent):
            continue
        scalar_indent = indent + (2 if line.lstrip().startswith("- ") else 0) if _YAML_SCALAR.search(line) else None
        fields.append(line)
    return "\n".join(fields)


def _json_file(git: GitWorkspace, baseline: str, path: str) -> dict[str, object]:
    try:
        data = json.loads(_file(git, baseline, path), object_pairs_hook=_distinct_fields)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _distinct_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate metadata field")
    return result


def _file(git: GitWorkspace, baseline: str, path: str) -> str:
    try:
        listing = git.run("--no-replace-objects", "--literal-pathspecs", "ls-tree", baseline, "--", path, check=False)
        if listing.returncode or not listing.stdout.startswith(("100644 blob ", "100755 blob ")):
            return ""
        ref = f"{baseline}:{path}"
        size = git.run("--no-replace-objects", "cat-file", "-s", ref, check=False)
        if size.returncode or not size.stdout.strip().isdigit() or int(size.stdout.strip()) > _MAX_METADATA_BYTES:
            return ""
        body = git.run("--no-replace-objects", "cat-file", "blob", ref, check=False, encoding="utf-8")
        text: str = body.stdout
        return "" if body.returncode else text
    except (GitError, OSError, UnicodeError):
        return ""


def _literal_path(path: str) -> bool:
    return bool(_SAFE_PATH.fullmatch(path)) and all(
        part and part not in {".", ".."} and not part.startswith("-") for part in path.split("/")
    )


def node_test_evidence_problem(gate: GateCommand, output: str) -> str | None:
    """A native runner's exit zero also covers skipped tests and empty modules."""
    if _recovered_target(gate) is None:
        return "verified native test has a different command"
    try:
        counts = json.loads(output, object_pairs_hook=_distinct_fields)
    except (ValueError, RecursionError):
        counts = None
    if not isinstance(counts, dict) or counts.get("evidence") != "stagemesh-node-v1" or not all(
        type(counts.get(key)) is int and counts[key] >= 0 for key in ("named", "tests", "passed", "skipped", "cancelled", "todo")
    ):
        return "verified native test runner did not report structured evidence"
    if counts["tests"] < 1 or counts["tests"] != counts["passed"] or any(counts[key] for key in ("skipped", "cancelled", "todo")):
        return "verified native test must report positive passing discovery with zero skips, cancellations or todo cases"
    if not 1 <= counts["named"] <= counts["passed"]:
        return "verified native test must execute a named case within the test file"
    return None


def _recovered_target(gate: GateCommand) -> str | None:
    if not gate.name.startswith(RECOVERY_GATE_PREFIX):
        return None
    target = gate.name.removeprefix(RECOVERY_GATE_PREFIX)
    return target if gate.command == ["node", "--test", target] and _NODE_TEST.fullmatch(target) and _literal_path(target) else None


def node_test_policy(gate: GateCommand) -> str | None:
    return _NODE_REPORTER_DIGEST if _recovered_target(gate) is not None else None


def node_test_reporter_argument() -> str:
    return _NODE_REPORTER_ARG


def node_test_target_digest(checkout: Path, gate: GateCommand) -> str | None:
    target = _recovered_target(gate)
    if target is None:
        return None
    try:
        path = checkout.resolve() / target
        if path.resolve(strict=True) != path or not path.is_file() or path.is_symlink():
            return None
        with path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()
    except (OSError, ValueError):
        return None
