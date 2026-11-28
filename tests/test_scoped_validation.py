from __future__ import annotations

import pytest

from stagemesh.contracts import GateCommand, parse_contract
from stagemesh.scoped_validation import parse_scoped_test_rules, scoped_required_tests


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
