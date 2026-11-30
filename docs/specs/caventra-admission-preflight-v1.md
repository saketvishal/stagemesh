# Caventra admission and capability preflight

Status: PROPOSED SPECIFICATION ONLY

Specification version: caventra-admission-preflight/1

Parent governance: issue 811, docs/sdd-governance-audit-811.md, and docs/caventra-capability-gap-audit-2026-11-30.md

Requirements: SM-CAV-001 through SM-CAV-006 only

## Authority and activation

This document specifies the first bounded remediation batch identified by the merged Caventra capability audit. It changes no runtime behavior, does not configure a consuming project, and grants no Caventra dispatch authority.

It becomes implementation authority only after:

1. this specification is reviewed independently at its exact commit;
2. its required repository checks pass;
3. its pull request merges to StageMesh main; and
4. the implementation starts from that merged specification commit and excludes this file from its write scope.

The implementation may reuse only the bounded scope-manifest and scoped-validation ideas from draft PR 870. It must not carry that branch's release metadata, hosted-merge behavior, broad recovery changes, stale generated artifacts, or unrelated lifecycle edits.

## Problem

StageMesh can enforce one frozen task contract, but it cannot currently prove the complete Caventra workload is internally consistent before coding starts. In particular, it has no queue-wide immutable snapshot and does not understand a delegated OpenSpec parent as a non-executable integration tracker. Task-type validation capability can therefore be discovered one failed task at a time.

The current audited Caventra denominator is:

- 77 active changes: 42 direct, 33 delegated, and two planning-only;
- 89 child drafts under delegated parents;
- 339 traced scenarios;
- five child scopes with implementation issues;
- four historical #4 child splits after an accepted parent delivery; and
- 80 child drafts that are project holds rather than executable tasks.

The implementation must stay repository-neutral. These counts belong in a deterministic fixture, not production constants.

## SM-CAV-001: immutable queue snapshot

StageMesh shall accept one project-owned JSON snapshot that binds the workload to an exact integration commit. The canonical default path is .stagemesh/workload-preflight.json. The read-only CLI may accept another explicit path, but unattended dispatch uses only the canonical project path.

The strict version-1 snapshot contains:

- schema_version equal to 1;
- one full lowercase Git base_revision;
- expected computed totals;
- active change records;
- delegated child records;
- stable task/source identities;
- exact source revisions and canonical issue-body digests from the already-refreshed StageMesh source cache;
- exact approved specification pins;
- manifest paths;
- accepted implementation dependencies;
- scenario ownership counts;
- project-hold or accepted/completed authority state; and
- a task-type capability declaration for each executable direct change.

Unknown fields, duplicate JSON keys, duplicate IDs, duplicate issue bindings, missing identities, invalid revisions, unbounded strings, malformed paths, cycles, inconsistent expected totals, or a snapshot over bounded size/count limits fail closed.

The report records the SHA-256 of canonical snapshot JSON, exact base, manifest blob identities, computed totals, per-change classifications, task-type coverage, and every blocking diagnostic. It performs zero provider calls, network calls, package installs, file writes, ledger writes, or issue mutations.

The snapshot is not allowed to assert its own source authority. Before classification, StageMesh compares every recorded source revision, state, issue-body digest, reciprocal task/spec binding, approved pin, and explicit hold with the complete read-only source state already stored by the normal StageMesh source refresh. Missing source state, an incomplete/admission-pending refresh, a changed revision or body, or any disagreement blocks the entire snapshot. The preflight does not fetch GitHub itself; a caller must complete the existing source refresh first. A project without a StageMesh source cache may use the standalone CLI only with an independently owner-pinned source record whose digest is itself named in the snapshot. Untrusted snapshot prose, labels, or status fields never substitute for either authority route.

Acceptance:

1. The complete fixture computes 77 active changes, 42 direct, 33 delegated, two planning-only, 89 children, and 339 scenarios.
2. Count drift, an unpaired record, malformed manifest, duplicate mapping, unknown dependency, or cycle blocks the entire snapshot.
3. Labels or prose status may be recorded as evidence but cannot override the structured authority state.
4. A clean identical rerun emits the same digest and classification.
5. Missing, incomplete, or stale source-cache evidence blocks globally without a network or provider call.

## SM-CAV-002: authority, pin, and dependency reconciliation

Every active change binds one full approved specification pin that is an ancestor of base_revision. The snapshot distinguishes a specification publication from an accepted implementation dependency. A specification issue or pin never satisfies an implementation dependency merely because it is closed or merged.

Authority states are exactly READY, ACCEPTED, PROJECT-HOLD, or HISTORICAL. READY is valid only for a direct executable change whose implementation dependencies are ACCEPTED, whose manifest and task capability preflight pass, and whose explicit hold is empty. ACCEPTED and HISTORICAL are never dispatched. PROJECT-HOLD remains visible with a bounded typed reason.

Acceptance:

1. A stale label cannot make a held task ready or an accepted dependency incomplete.
2. An unapproved, absent, non-ancestor, superseded, or malformed pin blocks the snapshot.
3. Every READY dependency edge terminates at an ACCEPTED implementation record.
4. Shared-file ordering is represented by dependency edges; two READY changes that write the same path without an ordering path block the snapshot.

## SM-CAV-003: delegated parent and child admission

A delegated manifest has scope delegated, an empty files list, and a non-empty list of distinct child change IDs. A delegated parent is always a non-executable integration tracker.

A planning-only manifest has scope planning-only and no files or children. It is never executable.

A direct manifest has scope omitted or direct and a non-empty list of distinct literal path/operation pairs. Supported operations are create, modify, and delete. Wildcards, absolute/traversal paths, control directories, duplicate case-folded paths, and unknown operations fail closed.

Child records distinguish issue materialization separately from active specification activation:

- ACTIVE-DIRECT: live implementation identity plus an active direct record, accepted exact pin, and atomic manifest;
- REGISTERED-PROJECT-HOLD: live implementation identity exists, but its child specification is not accepted/pinned/active, so it remains PROJECT-HOLD;
- DRAFT: no executable implementation identity, therefore PROJECT-HOLD; and
- HISTORICAL: preserved reference after accepted parent delivery, never reopened.

Acceptance:

1. No delegated parent or planning-only record can become READY or bind a provider contract.
2. All delegated children are declared once by exactly one parent.
3. An ACTIVE-DIRECT child must resolve to one direct active record. A REGISTERED-PROJECT-HOLD child must have one source identity but must not claim an active direct record. A DRAFT has neither.
4. The complete fixture classifies two ACTIVE-DIRECT, three REGISTERED-PROJECT-HOLD, four HISTORICAL, and 80 DRAFT children, for five issue-materialized children and 89 total child records.
5. Parent completion remains separate from child readiness and requires its project integration checklist outside this batch.

## SM-CAV-004: governed planning input

The immutable workload result is an admission input, not a second planning framework. Task selection and contract binding shall use the same classification and manifest binding. A non-ready task is excluded before provider dispatch and a direct explicit attempt fails with a typed refusal.

This batch shall not fetch GitHub, rewrite source issues, generate tasks, approve plans, or change accountable approval. It exposes exact structured reasons so the existing planner and challenger can consume project facts without asking the founder to resolve an answer already present in the snapshot.

Acceptance:

1. Queue-wide invalidity blocks a run window before provider readiness refresh or provider invocation.
2. A delegated, planning-only, accepted, historical, or held task is unplannable with a typed workload reason.
3. A READY task remains subject to existing governed planning and accountable approval.
4. Removing or changing the canonical snapshot after selection makes contract binding fail closed.

## SM-CAV-005: exact scope and shared-file ordering

For a READY direct task, the frozen task contract must exactly equal the approved direct manifest paths and file operations. The manifest itself, specification files, StageMesh control files, and protected project paths cannot be granted by implication.

The manifest commit is the approved pin or another explicitly bound ancestor recorded in the snapshot. StageMesh reads the manifest blob from Git, verifies it is unchanged at base_revision, and records the blob identity. It never reads a candidate copy as authority.

Acceptance:

1. Missing, extra, renamed, wildcard, wrong-operation, duplicate, or protected paths block before implementation.
2. A manifest changed between its authority revision and base_revision blocks.
3. Create/modify/delete operations agree with the frozen base tree.
4. Conflicting direct writers require a dependency path; unrelated ordered work remains admissible.

## SM-CAV-006: task-type capability preflight

Every executable direct record declares exactly one of these types: typescript-node, python-api, ui-browser, workflow, multi-package, data-migration, or recovery. Its bounded capability object is deterministic project data, not provider output.

Capability declarations are feasibility claims that StageMesh derives and cross-checks against the exact base tree and approved manifest operations. Every referenced target, project marker, workflow, package, profile, route, viewport manifest, checkpoint, and aggregate gate must either exist as a regular file at base_revision or be an explicitly authorized create operation in the direct manifest. Command arguments that name files must resolve to those literal paths; working directories stay inside the project; aggregate gates must remain in the frozen task contract. A declaration cannot turn a missing executable, script, profile, workflow, or evidence route into a pass. UI and hosted descriptors prove only that an exact-candidate evidence route is structurally possible; they never claim the evidence was executed.

Required positive and negative semantics:

| Type | Positive requirement | Fail-closed requirement |
| --- | --- | --- |
| typescript-node | Exact named Node test plus aggregate check | Missing target/script, skipped/cancelled allowance, or invented package edit |
| python-api | Project-local Python marker and exact focused plus aggregate checks | Ambient/global environment, wrong checkout, or missing target |
| ui-browser | Exact-candidate, loopback-only route/viewport/hash evidence and independent decision requirement | Missing, stale, non-loopback, wrong-candidate, or unreviewed capture |
| workflow | Authorized existing workflow, exact pull-request head, named job and step | Unauthorized workflow, merge-preview substitution, skipped or continue-on-error check |
| multi-package | At least two named packages, package checks, aggregate check, and dependency order | One-package-only evidence or unordered shared writes |
| data-migration | Disposable local profile plus transaction, migration, rollback, and restart checks | Live/nonlocal endpoint, missing rollback/restart, or destructive unbounded operation |
| recovery | Planning, implementation, and validation checkpoints with immutable identity preservation | Changed spec/base/candidate or uncertain process ownership |

Commands are strict argument arrays with bounded working directories/timeouts. They are validated and reported, not executed by workload preflight. Existing candidate validation remains responsible for running them later.

Acceptance:

1. One positive fixture for every type passes without starting a subprocess.
2. At least one negative fixture for every type fails with a stable type-specific code.
3. All seven types are represented among the READY fixture records.
4. Preflight never invents a command, file, workflow, environment, decision, or evidence result.
5. Removing or changing any referenced base-tree file, aggregate contract gate, or authorized create operation fails with a stable feasibility code.

## Runtime integration points

The implementation may add one workload-preflight module and the smallest necessary integration in:

- src/stagemesh/scope_manifest.py;
- src/stagemesh/scoped_validation.py;
- src/stagemesh/workload_preflight.py;
- src/stagemesh/task_selection.py;
- src/stagemesh/contract_binding.py;
- src/stagemesh/run_window.py;
- src/stagemesh/cli.py;
- focused tests for those modules; and
- docs/run-window.md for the operator-visible command and boundary.

No other production file is authorized without a new specification revision.

## Required verification

The exact implementation head must pass:

1. a 77/89/339 full synthetic fixture with provider, network and subprocess entry points replaced by assertions that they were not called;
2. direct, delegated, and planning-only manifest positive and negative tests;
3. dependency, pin ancestry, count, cycle, duplicate, shared-file, and immutability negative tests;
4. two-active-direct/three-registered-held/four-historical/80-draft child classification;
5. all seven task-type positive cases and type-specific negative cases;
6. task-selection exclusion and contract-binding refusal tests;
7. run-window global preflight refusal before provider refresh;
8. read-only CLI output and deterministic digest tests;
9. legacy behavior with no canonical workload snapshot;
10. source-cache missing, incomplete, stale-body, changed-pin, new-hold, and reciprocal-binding mismatch cases;
11. exact-base feasibility failures for every task type, including a missing referenced file and a lost aggregate gate;
12. affected focused regression tests, repository quality checks, attribution, Linux CI, and Windows CI; and
13. independent exact-head code-versus-spec review.

The final report must list every requirement that was not actually executed as NOT_VERIFIED. Green unit tests alone do not authorize Caventra pickup.

## Non-goals and hard boundaries

This batch does not:

- modify Caventra files, issues, labels, contracts, configuration, or code;
- fetch or mutate GitHub during workload preflight;
- run a provider, browser, workflow, database, migration, or recovery scenario;
- start a Caventra task or the ten-task qualification;
- wire objective-governance verdicts;
- implement provider/reviewer qualification, host certification, delivery, hosted merge, release, or cloud deployment;
- carry PR 871, PR 872, or PR 866 behavior;
- make a project hold into a StageMesh defect; or
- claim StageMesh or Caventra is qualified after this component batch.

After this batch merges, the capability matrix must be re-audited. SM-CAV-007 onward remains blocked until its own bounded authority.

## Amendment rule

After merge, this file is immutable implementation authority. Any requirement or allowed-path change needs a new versioned specification, independent exact-head review, required CI, and an accepted merge. The implementation branch must not edit this file.
