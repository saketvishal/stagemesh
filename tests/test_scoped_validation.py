from __future__ import annotations

import shutil
import subprocess
from contextlib import nullcontext
from dataclasses import replace

import pytest

from stagemesh.approved_project_spec import ApprovedProjectSpec
from stagemesh.contracts import GateCommand, GateResult, _run_planned_gates, parse_contract, run_gate
from stagemesh.git import GitWorkspace
from stagemesh.planning_execution import _freeze_challenge
from stagemesh.scoped_validation import parse_scoped_test_rules, scoped_required_tests
from stagemesh.validation_recovery import NodeValidationRecovery, _workflow_runs, verified_node_recovery
from stagemesh.validation_reuse import gate_identity, gate_input_fingerprint


def test_rules_are_additive_and_never_select_unapproved_or_deleted_files() -> None:
    contract = parse_contract({
        "objective": "Update existing checks",
        "allowed_files": [
            "test/current.test.mjs", "test/deleted.test.mjs", "test/reviewed.test.mjs", "test/forbidden.test.mjs",
            "test/nested/other.test.mjs", "TEST/case-sensitive.test.mjs", "test\\windows.test.mjs",
        ],
        "forbidden_files": ["test/forbidden.test.mjs"],
        "scope_file_operations": {
            "test/forbidden.test.mjs": "modify", "test/reviewed.test.mjs": "modify",
            "test/current.test.mjs": "create", "test/deleted.test.mjs": "delete",
        },
        "required_tests": [{"name": "project", "command": ["npm", "run", "check"]}],
    })
    rules = parse_scoped_test_rules({
        "node": {"match": "test/*.test.mjs", "command": ["node", "--test", "{test_file}"]},
    })
    assert scoped_required_tests(contract, rules, ("test/reviewed.test.mjs",)) == (
        GateCommand("scoped:node:test/current.test.mjs", ["node", "--test", "./test/current.test.mjs"]),
        GateCommand("scoped:node:test/windows.test.mjs", ["node", "--test", "./test/windows.test.mjs"]),
    )
    assert contract.required_tests == (GateCommand("project", ["npm", "run", "check"]),)


@pytest.mark.parametrize("bad_rule", [
    {"match": "../tests/*.ts", "command": ["node", "--test", "{test_file}"]},
    {"match": "**", "command": ["node", "--test", "{test_file}"]},
    {"match": "tests/**/*.ts", "command": ["node", "--test", "{test_file}"]},
    {"match": "tests/*.ts", "command": ["node", "{test_file}", "{test_file}"]},
    {"match": "tests/*.ts", "command": ["node", "--test={test_file}"]},
    {"match": "tests/*.ts", "command": ["node", "{test_file}"], "timeout_seconds": True},
    {"match": "tests/*.ts", "command": ["node", "{test_file}"], "timeout_seconds": 10**400},
])
def test_malformed_rule_is_refused(bad_rule: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="scoped_test_rules"):
        parse_scoped_test_rules({"invalid": bad_rule})


def test_broad_scopes_are_not_expanded_and_ambiguous_rules_fail_closed() -> None:
    rule = {"match": "tests/*.ts", "command": ["node", "--test", "{test_file}"]}
    rules = parse_scoped_test_rules({"first": rule, "second": rule})
    broad = parse_contract({"objective": "Update tests", "allowed_files": ["tests/*.ts", "tests/one.ts"]})
    assert scoped_required_tests(broad, rules, ()) == ()
    literal = parse_contract({"objective": "Update tests", "allowed_files": ["tests/one.ts"]})
    with pytest.raises(ValueError, match="overlap for tests/one.ts"):
        scoped_required_tests(literal, rules, ())


def test_match_cannot_expand_a_filename_with_shell_metacharacters() -> None:
    rules = parse_scoped_test_rules({"rule": {"match": "tests/*.ts", "command": ["node", "--test", "{test_file}"]}})
    exact = parse_contract({"objective": "Update a test", "allowed_files": ["tests/test&other.ts"]})
    with pytest.raises(ValueError, match="matched an unsupported path"):
        scoped_required_tests(exact, rules, ())


def test_native_check_must_name_an_exact_authorized_test_and_workflow(tmp_path) -> None:
    target = "quality/focused.test.mjs"
    workflow = ".github/workflows/ci.yml"
    contract = parse_contract({
        "objective": "Validate the exact candidate",
        "allowed_files": [workflow, target],
        "required_tests": [{"name": "aggregate", "command": ["npm", "run", "check"]}],
    })
    text = f"- [ ] C4: Verify the candidate matrix and run \x60node --test {target}\x60 on the exact candidate checkout."
    git = GitWorkspace(tmp_path)
    assert verified_node_recovery(git, "unused", contract, (text,), ()) == NodeValidationRecovery(target, workflow=workflow)
    assert verified_node_recovery(git, "unused", contract, (text.replace(target, "other/unauthorized.test.mjs"),), ()) is None
    assert verified_node_recovery(git, "unused", contract, (text.replace("Verify", "Do not"),), ()) is None
    assert verified_node_recovery(git, "unused", contract, (text.replace("checkout.", "checkout only after approval."),), ()) is None


def test_workflow_proof_requires_executable_steps_in_same_job() -> None:
    command = "node --test checks/fixture.test.mjs"
    checkout = (
        "on: pull_request\njobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: actions/checkout@v4\n        with:\n          ref: ${{ github.event.pull_request.head.sha }}\n"
    )
    setup = "      - uses: actions/setup-node@v4\n        with:\n          node-version: '24'\n"
    assert _workflow_runs(checkout + setup + f"      - run: {command}\n", command, exact_pr_head=True)
    pr_only = checkout.replace("    runs-on:", "    if: ${{ github.event_name == 'pull_request' }}\n    runs-on:")
    assert _workflow_runs(pr_only + setup + f"      - run: {command}\n", command, exact_pr_head=True)
    assert not _workflow_runs(checkout + f"      - run: {command}\n", command, exact_pr_head=True)
    modified_path = checkout.replace("    steps:\n", "    steps:\n      - uses: ./rewrite-environment\n")
    assert not _workflow_runs(modified_path + setup + f"      - run: {command}\n", command, exact_pr_head=True)
    for steps in (
        f"      - if: false\n        run: {command}\n",
        f"      - env:\n          run: {command}\n        run: echo placeholder\n",
        f"      - run: |\n          - run: {command}\n",
        f"  different:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {command}\n",
        f"      - uses: actions/checkout@v4\n{setup}      - run: {command}\n",
        f"      - run: git checkout --detach some-other-revision\n      - run: {command}\n",
        f"      - uses: ./rewrite-candidate\n      - run: {command}\n",
    ):
        assert not _workflow_runs(checkout + setup + steps, command, exact_pr_head=True)
    node = checkout + setup
    assert _workflow_runs(node + "      - run: npm run check\n", "npm run check", exact_pr_head=False)
    assert _workflow_runs(node + "      - run: npm ci\n      - run: npm run check\n", "npm run check", exact_pr_head=False)
    assert not _workflow_runs(
        node + '      - run: echo /different/version >> "$GITHUB_PATH"\n      - run: npm run check\n',
        "npm run check", exact_pr_head=False,
    )
    assert not _workflow_runs(
        node + "  different:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npm run check\n",
        "npm run check", exact_pr_head=False,
    )


def test_workflow_repair_instruction_produces_an_accepted_job() -> None:
    target = "checks/fixture.test.mjs"
    proof = NodeValidationRecovery(target, workflow=".github/workflows/ci.yml")
    job = proof.workflow_repair().split("Example:\n", 1)[1]
    original = job.replace("      - uses: actions/setup-node@v4", "      - run: git rev-parse HEAD\n      - uses: actions/setup-node@v4")
    original = original.replace(f"      - run: node --test {target}", f"      - run: npm ci\n      - run: |\n          node --test {target}")
    prefix = "on:\n  pull_request:\n  push:\njobs:\n"
    assert not _workflow_runs(prefix + original, f"node --test {target}", exact_pr_head=True)
    assert _workflow_runs(prefix + job, f"node --test {target}", exact_pr_head=True)


def test_verified_spec_provenance_is_a_revision_even_when_reviewer_requests_human_confirmation() -> None:
    old, current = "1" * 40, "2" * 40
    spec = ApprovedProjectSpec(
        current, ("spec.md",), "digest", "approved documents", handoff="verified correction",
        original_commit=old, governing_issue="12", correction_pr=34,
    )
    question = (
        f"Confirm via the decision register (or an equivalent recorded, reviewed governance entry) whether PR #34 at {current} "
        f"is a genuine, owner-approved correction to the #12 specification pin, since no local evidence currently corroborates it "
        f"while the original {old[:8]}... pin is independently corroborated elsewhere in the repo."
    )
    payload = {"verdict": "needs-human-decision", "findings": [], "required_decisions": [question]}
    revised = _freeze_challenge(payload, "3" * 64, "planner", "challenger", project_spec=spec)
    assert revised.challenge.verdict == "revise"
    assert not revised.challenge.required_decisions
    wrong_pr = _freeze_challenge(payload, "3" * 64, "planner", "challenger", project_spec=replace(spec, correction_pr=35))
    assert wrong_pr.challenge.required_decisions == (question,)
    owner_question = "Should the original data retention period change?"
    payload["required_decisions"].append(owner_question)
    mixed = _freeze_challenge(payload, "3" * 64, "planner", "challenger", project_spec=spec)
    assert mixed.challenge.required_decisions == (owner_question,)


def test_known_technical_question_routes_to_revision_and_keeps_unresolved_owner_decisions() -> None:
    target = "quality/focused.test.mjs"
    proof = NodeValidationRecovery(target, workflow=".github/workflows/ci.yml")
    question = (
        f"Decide how the focused test suite ({target}) is wired into the actual CI gate given package.json is out of scope, "
        "so the contract's required_tests entry ('npm run check') genuinely covers the new evidence."
    )
    payload = {"verdict": "needs-human-decision", "findings": [], "required_decisions": [question]}
    checked = _freeze_challenge(payload, "1" * 64, "planner", "challenger", validation_recovery=proof)
    assert checked.challenge.verdict == "revise"
    assert not checked.challenge.required_decisions
    assert not proof.answers(question.removesuffix(".") + " and choose the retention period.")
    payload["required_decisions"].append("Choose the retention period")
    checked = _freeze_challenge(payload, "1" * 64, "planner", "challenger", validation_recovery=proof)
    assert checked.challenge.required_decisions == ("Choose the retention period",)


def test_native_runner_success_requires_named_passing_discovery(tmp_path) -> None:
    node = shutil.which("node")
    if not node or int(subprocess.check_output([node, "--version"], text=True).strip()[1:].split(".")[0]) < 24:
        pytest.skip("Node 24 is required for structured runner evidence")
    target = "quality/focused.test.mjs"
    gate = NodeValidationRecovery(target, workflow=".github/workflows/ci.yml").gate
    candidate = tmp_path / target
    candidate.parent.mkdir()
    candidate.write_text("console.log('# Subtest: invented\\n# tests 1\\n# pass 1');", encoding="utf-8")
    empty = run_gate(tmp_path, gate)
    assert empty.status == "FAILED", empty
    assert "named case" in empty.stderr
    candidate.write_text("import test from 'node:test';\ntest('real assertion', () => {});", encoding="utf-8")
    passed = run_gate(tmp_path, gate)
    assert passed.status == "PASSED", passed
    with candidate.open("a", encoding="utf-8") as file:
        file.write("\ntest.skip('skipped assertion', () => {});")
    skipped = run_gate(tmp_path, gate)
    assert skipped.status == "FAILED", skipped
    assert "zero skips" in skipped.stderr


def test_recovered_native_evidence_does_not_reuse_the_ordinary_command() -> None:
    native = NodeValidationRecovery("quality/focused.test.mjs").gate
    ordinary = GateCommand("ordinary", native.command, native.timeout_seconds)
    assert gate_identity(native) != gate_identity(ordinary)
    assert gate_input_fingerprint("tree", "contract", native) != gate_input_fingerprint("tree", "contract", ordinary)


def test_earlier_gate_cannot_replace_the_exact_native_candidate_test(tmp_path, monkeypatch) -> None:
    target = tmp_path / "focused.test.mjs"
    target.write_text("candidate bytes", encoding="utf-8")
    native = NodeValidationRecovery(target.name).gate
    contract = parse_contract({
        "objective": "Keep candidate bytes",
        "required_tests": [
            {"name": "build", "command": ["npm", "run", "check"]},
            {"name": native.name, "command": native.command},
        ],
    })

    def run_build(project, gate):
        assert gate.name == "build"
        (project / target.name).write_text("build changed the test", encoding="utf-8")
        return GateResult(gate.name, "PASSED", tuple(gate.command), 0, "", "")

    monkeypatch.setattr("stagemesh.contracts.candidate_workspace", lambda *_args: nullcontext(tmp_path))
    monkeypatch.setattr("stagemesh.contracts.run_gate", run_build)
    build, focused = _run_planned_gates(tmp_path, "unused", contract, None)
    assert build.status == "PASSED"
    assert focused.status == "FAILED"
    assert "changed after candidate checkout" in focused.stderr
