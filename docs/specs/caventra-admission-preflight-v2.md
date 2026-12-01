# Caventra admission and capability preflight amendment

Status: PROPOSED SPECIFICATION ONLY

Specification version: caventra-admission-preflight/2

Amends: docs/specs/caventra-admission-preflight-v1.md

Parent governance: issue 811, docs/sdd-governance-audit-811.md, and docs/caventra-capability-gap-audit-2026-11-30.md

Requirements: SM-CAV-004 and SM-CAV-006 corrections only

## Authority and activation

This document is a narrow amendment to version 1. It changes no runtime behavior and grants no Caventra dispatch authority. Version 1 remains authoritative except for the exact additions below.

This amendment becomes implementation authority only after:

1. this specification is reviewed independently at its exact commit;
2. its required repository checks pass;
3. its pull request merges to StageMesh main; and
4. the implementation head descends from that merged specification commit and excludes this file from its write scope.

## Reason for amendment

Independent exact-head review found that version 1's requirement to reject a changed workload after selection cannot be composed safely across every existing runner using only the original integration points. Serial explicit selection and parallel batch selection must freeze the selected workload identity before planning, claim acquisition, or provider work. Contract binding must then require that exact identity.

The same review found that command validation must reject an undeclared bare filename even when that file is absent from the base tree and therefore cannot be detected by existence or path-separator heuristics.

## SM-CAV-004 amendment: selected workload identity

The selected workload identity is the exact tuple of canonical snapshot digest, base revision, active change ID, and manifest blob. A configured workload selection shall carry that tuple in selection data and persist it before planning, claim acquisition, or provider work. Contract binding fails closed when the tuple is absent or differs from the current validated workload.

Serial explicit/automatic selection and parallel batch selection use the same behavior. A snapshot change between ranking and freezing, or between freezing and binding, blocks without auto-planning, claim acquisition, or provider invocation. Legacy projects without a canonical workload snapshot retain their current behavior.

Acceptance:

1. A valid 77/89/339 snapshot is selected, then scenario ownership is redistributed while all totals remain valid; binding refuses the changed digest.
2. Binding a configured READY task without a frozen selection identity refuses with a stable typed reason.
3. Serial automatic and explicit selection freeze before contract creation or governed planning.
4. Parallel batch selection freezes each chosen task before contract creation or governed planning.
5. A configured serial and parallel integration fixture proves that a post-selection mutation cannot reach planning, claim acquisition, or provider entry points.
6. The frozen identity survives a store reopen and is revalidated before binding.

## SM-CAV-006 amendment: typed command arguments

Every command descriptor shall distinguish authorized file targets from non-file arguments without relying on slash characters or base-tree existence. In addition to `targets`, the strict descriptor contains `non_file_args`. Every argument after the executable appears in exactly one of those declarations. Every target is a bounded literal project path authorized by the manifest. A non-file argument is either an option beginning with `-` or a bounded alphanumeric identifier; it cannot contain a slash, backslash, dot, whitespace, control character, URL syntax, or path traversal. Both declarations are distinct and duplicate-free.

A relative bare filename such as `outside.test.js` is therefore a file argument and must appear exactly in `targets` and the approved manifest. It cannot be mislabeled as a non-file argument. Absolute, traversal, control, reserved-device, undeclared, duplicate, or differently spelled file arguments fail closed.

Project-local command executables remain separate from targets and must resolve to an executable regular blob at the exact base. System executables must resolve through the validated host command path. Preflight executes neither form.

Acceptance:

1. An undeclared bare filename with a conventional file suffix fails even when absent from the base.
2. An undeclared traversal, absolute, control, or Windows reserved-device argument fails.
3. A declared target must appear exactly in the argument vector and approved manifest.
4. A project-local executable with non-executable Git mode fails.
5. Existing seven-type positive fixtures remain provider-free and subprocess-free.

## Additional runtime integration points

Version 1's runtime integration list is extended only by:

- src/stagemesh/run_ready.py, solely to carry and freeze one selected workload identity before serial planning, claim, or provider work;
- src/stagemesh/parallel.py, solely to carry and freeze one selected workload identity before parallel planning, claim, or provider work;
- focused serial integration tests in tests/test_run_ready.py; and
- focused parallel integration tests in tests/test_parallel.py.

No other production file is authorized by this amendment. These additions do not authorize lifecycle redesign, provider routing, recovery behavior, hosted merging, release work, or Caventra project changes.

## Required verification

The exact implementation head must pass version 1's complete verification list plus:

1. the configured-workload serial integration cases in this amendment;
2. the configured-workload parallel integration cases in this amendment;
3. undeclared bare-filename and project-local executable-mode negative cases;
4. independent exact-head code-versus-version-1-and-version-2 review; and
5. attribution, repository quality, Linux CI, and Windows CI on the same exact head.

Any unexecuted item is reported as NOT_VERIFIED. This amendment does not qualify StageMesh or authorize a Caventra task.
