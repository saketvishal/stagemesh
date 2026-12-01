# Caventra delivery, recovery, and objective gate

Status: PROPOSED SPECIFICATION ONLY

Specification version: caventra-delivery-recovery-objective/1

Parent governance: issue 811, `docs/sdd-governance-audit-811.md`, `docs/caventra-capability-gap-audit-2026-11-30.md`, and `docs/caventra-capability-gap-reaudit-sm-cav-001-006-2026-12-01.md`

Requirements: residual SM-CAV-004 and SM-CAV-007 through SM-CAV-010 only

Base at specification creation: `ec7f81c43ec88366106d51723215acadffafc522`

## Authority and activation

This document grants no runtime authority by itself. It becomes implementation authority only after:

1. this specification is reviewed independently at its exact commit;
2. attribution, Linux, and Windows repository checks pass for that exact commit;
3. its pull request merges to StageMesh main; and
4. an implementation branch descends from that merge and excludes this file and every other governing specification from its write scope.

The implementation shall use deterministic synthetic providers, hosting adapters, process identities, and workload fixtures. It shall not dispatch a Caventra task, modify Caventra product code, call a live or paid provider, start a browser or database, refresh release PR #866, implement optional hosted fast-forward PR #871, or start SM-CAV-011 installed-host or ten-task qualification.

## Problem and existing controls

PR #877 merged the queue-wide workload preflight. The post-merge re-audit closed four of 16 original product gaps and left 12 open. One residual defect is inside SM-CAV-004: serial and parallel selection freeze the workload identity, but contract creation and deterministic auto-planning can begin without revalidating it. A valid post-freeze mutation can therefore reach auto-planning before later contract binding refuses it.

StageMesh already has reusable controls for the remaining batch:

- PR #873 stage-command receipts and provider readiness;
- provider-pool independence and exact execution identity;
- durable claims, executions, candidates, evidence, worktrees, delivery records, and recovery;
- PR-only governed delivery, exact-head checks, external-merge reconciliation, and guarded integration;
- immutable objective plan, challenge, and evaluation artifacts in `objective_governance.py`; and
- bounded planning/recovery candidates in draft PR #872.

This batch composes and closes the missing runtime boundaries. It must not create a second scheduler, delivery engine, objective framework, provider registry, or recovery ledger. Draft PR #872 is evidence and a source of narrowly reusable changes, not merge authority. Its stale base, release work, broad prose-recovery heuristics, unrelated UI/output changes, and any change not required by this specification are excluded.

## Shared deterministic rules

All decisions added by this specification shall be pure or receipt-backed and fail closed on malformed, missing, duplicated, ambiguous, stale, or conflicting data. A provider response, PR description, issue comment, label, or free-form prose field cannot create authority.

Every accepted receipt shall bind the exact task, repository, baseline, frozen workload identity when configured, contract digest, planning artifacts when configured, candidate SHA when one exists, provider command identity where applicable, and lifecycle boundary. A receipt for another boundary or identity is not reusable.

The implementation shall expose stable typed reason codes. Human-readable text may add context but must not be the value that determines admission, recovery, or promotion.

## Residual SM-CAV-004: frozen authority before planning

For a project with a canonical workload snapshot, the frozen workload selection is a mandatory planning input. The serial and parallel runners shall re-read and compare the current snapshot/base/change/manifest identity with the frozen selection before any of these boundaries:

1. stale generated-contract refresh;
2. contract creation or deterministic auto-planning;
3. governed planning/challenge/approval evaluation;
4. claim acquisition;
5. IMPLEMENT or REVIEW provider readiness or dispatch; and
6. resumed or replacement execution.

The comparison shall use the shared workload verifier from the admission batch. It shall not reconstruct identity from a contract, task title, label, provider output, or cached success flag. A configured task without a frozen identity, or whose identity changed, refuses with `workload_selection_missing` or `workload_selection_changed` before the protected boundary. The refusal preserves the task, prior contract, candidate, evidence, worktree, and audit history. A contract artifact that predates the current selection is not refreshed or silently accepted.

The serial and parallel paths shall call one enforcement function. A second enforcement at contract binding remains required; the early fence does not replace later candidate, review, integration, or promotion revalidation. Legacy projects without a canonical workload snapshot retain their current behavior.

Planning findings shall use frozen approved records. A question answered by those records becomes a typed `revise` finding and receives one independent rechallenge. Only a choice not answered by current authority may become `PROJECT-HOLD`. The approved caller-supplied role-schema fact represented by the synthetic #5 case must not be escalated to the founder.

Acceptance:

1. A serial fixture freezes a valid selection, redistributes scenarios without changing 77/89/339 totals immediately after freeze, removes the old contract, and proves that contract creation, auto-planning, claim acquisition, and provider readiness were not called.
2. The equivalent parallel fixture proves the same boundary for every selected task in the batch.
3. Mutation after contract creation but before claim or provider readiness is refused by the later revalidation and preserves the stale artifact as evidence without using it.
4. Missing, malformed, or stale frozen identity produces one typed refusal and no provider or task command.
5. Store reopen preserves the frozen identity and applies the same comparison before resume.
6. The approved synthetic #5 fact enters bounded revision and independent rechallenge; a distinct unresolved product choice remains `PROJECT-HOLD` with its source and exact question.

## SM-CAV-007: provider and independent-review qualification

The governed path shall make one provider qualification decision before each IMPLEMENT and REVIEW dispatch. It shall reuse the stage-command identity and receipt rules merged in PR #873 and the current provider pool; it shall not add a Caventra-specific provider route.

Qualification shall record:

- selected stage, provider, canonical execution actor, resolved executable, canonical stage arguments, and command digest;
- permission/authentication state, session/readiness result, bounded usage or cost availability when the adapter reports it, and the time of the check;
- whether the result was executed, cancelled, partial, unavailable, skipped, or passed; and
- for REVIEW, the implementer lineage, selected reviewer identity, and the exact independence decision.

Unknown, skipped, cancelled, partial, timed-out, or malformed readiness is not PASS. IMPLEMENT and REVIEW receipts cannot be exchanged. Reconfiguration or command drift invalidates an earlier receipt. Same canonical actor always fails independence. Same provider also fails when the configured independent-review policy requires a distinct provider. A fallback reviewer earns its own receipt and cannot inherit the failed actor's identity.

A workload record marked for a qualified specialist or unresolved owner decision remains `PROJECT-HOLD`. Ordinary model review, provider availability, or a passing code review cannot satisfy that hold or relabel it as a StageMesh failure.

Acceptance:

1. Synthetic distinct IMPLEMENT and REVIEW actors with exact PR #873 command receipts pass to their respective dispatch boundaries.
2. Same actor, forbidden same provider, missing actor, command drift, stale executable, and cross-stage receipt reuse fail before process start.
3. Cancellation, partial JSON, timeout, authentication failure, exhausted budget, and unavailable independent review preserve the task and produce honest non-PASS evidence.
4. Alternate-reviewer recovery runs at most one newly qualified actor at a time and never turns the failed receipt into success.
5. A specialist hold and an owner-decision hold remain `PROJECT-HOLD`; no provider is invoked for either.
6. The fixture records zero live provider calls and proves that permission, session, and usage fields are reported as simulated or NOT_VERIFIED rather than inferred.

## SM-CAV-008: durable execution and bounded recovery

The existing ledger remains the authority for claims, executions, candidates, evidence, and delivery. Each recoverable boundary shall persist enough immutable identity to decide after a process or runner restart whether to resume, retry once, refuse, or wait. Absence of proof never authorizes a second provider call.

The durable identity set is: task, repository, frozen workload selection when configured, baseline, contract, plan, challenge, approval receipt, lifecycle stage, claim, execution and process owner, provider command receipt, worktree, candidate, validation, review, integration, PR, and merge observation. A boundary records only the identities that exist at that point; later recovery cannot invent an earlier identity.

Recovery rules:

1. a live or unknown process owner retains its claim and blocks replacement;
2. a provably dead process can be terminalized once, after which one replacement execution may be created with a new identity and the same frozen authority;
3. a durable candidate, PR, validation, or review record is reused only for the exact bound identity and never by provider-output similarity;
4. source refresh re-evaluates stale evidence once, preserves genuine owner/specialist holds, and publishes one complete source snapshot before governed planning reads it;
5. a targeted workflow-evidence repair is attempted at most once for the same finding identity and exact task inputs; recurrence preserves the candidate and records a typed exhausted owner instead of looping; and
6. a technical provenance question that current approved records answer follows bounded revision/rechallenge, while a genuine choice remains held.

Recovery may retry transient reads with the existing bounded retry controls. It must not force-delete a claim, kill an unknown process, create a second PR, substitute another branch, weaken a gate, or ask the founder to operate the runner.

Acceptance:

1. A table-driven synthetic journey interrupts after freeze, planning, claim, implementation handoff, candidate recording, validation, review, PR publication, and merge observation; reopening the Store preserves all earlier identities.
2. Replaying every cut point produces at most one candidate, one PR publication, one active claim, and one provider execution per execution identity.
3. Live, dead, unknown, malformed, and missing process-owner cases take the exact rule above.
4. Source refresh interruption exposes either the prior complete snapshot or the next complete snapshot, never a mixed approval/pin view.
5. Fresh installation and an existing ledger containing a stale approved-spec dependency reach the same typed classification.
6. Repeated identical workflow-proof failure stops after one targeted repair and preserves the exact candidate, findings, retry receipt, and next owner.
7. An unrelated ready task continues while another task is under a genuine project hold.

## SM-CAV-009: exact PR, CI, and merge delivery

The Caventra governed profile remains PR-only. Local integration success is not upstream delivery. Publication, hosted-check observation, independent review, promotion, merge, and external-merge reconciliation shall use one exact delivery identity: repository, task, candidate SHA, PR number and URL, head SHA, base ref, required-check policy, approval receipt when configured, and observed merge commit.

The runtime shall distinguish candidate-head evidence from merge-preview evidence. Only configured required checks for the exact candidate head can satisfy promotion. A missing, skipped, cancelled, neutral, stale, or failed required check blocks. A changed head, changed base, stale review, missing independent review, unresolved finding, or ambiguous merge ancestry blocks without opening another PR.

When a PR is merged outside StageMesh, reconciliation shall verify the configured repository, recorded PR, published head, current merged head, base, required exact-head checks, candidate containment, merge ancestry, and authorized merge actor where the current policy requires it. Only then may it record the accepted merge and close the upstream issue. The observation is idempotent.

Acceptance:

1. A synthetic governed task publishes exactly one PR for the reviewed candidate and records its exact identity.
2. Exact-head success for every named required check permits promotion; merge-preview-only success does not.
3. Changed head/base, stale review, missing/skipped/cancelled/failed check, unresolved finding, and unverified ancestry each block with no merge call.
4. Restart while checks are pending resumes the same PR and does not republish or duplicate a follow-up.
5. An externally merged unchanged head and an authorized, fully revalidated changed head reconcile once; every failed identity or ancestry case remains unmerged in StageMesh evidence.
6. Optional hosted fast-forward mode from PR #871 is neither imported nor required.

## SM-CAV-010: objective outcome blocks delivery

This section wires the existing objective-governance artifacts into the normal runtime; it does not redesign objective planning.

An objective-delivery task is the single terminal task in one latest valid objective plan: no other plan task depends on it, and its transitive dependency closure covers every other task in that plan. Component tasks may complete through their normal exact-evidence gates so the terminal task can consume their results; they do not independently claim that the whole objective was delivered. A plan with zero or multiple terminal tasks, an incomplete terminal dependency closure, or more than one active latest plan naming the same terminal task is `objective_binding_ambiguous` and blocks objective delivery. A task that is not such a terminal task follows the existing non-objective path. The runtime shall load the complete immutable plan lineage, the accepted challenge for the active plan, and the exact candidate-bound evaluation using the existing safe-path and digest checks.

For promotion, integration, DONE, PR publication, merge, or external-merge reconciliation of an objective-delivery task, one shared objective-delivery decision shall require:

- the active plan and accepted challenge identities;
- the terminal task and every plan dependency to be represented without cycles or unknown task IDs;
- exact current candidate and bound contract/validation/review/integration evidence for each completed plan task;
- criterion evidence references that name the task, candidate, evidence kind, and digest they claim;
- an evaluator distinct from every implementation identity;
- evaluation candidate equal to the candidate being promoted; and
- computed verdict `ACHIEVED`.

The decision shall recompute evidence bindings from the Store and immutable artifacts. A verdict string alone is insufficient. An `ACHIEVED` record with stale, incomplete, unknown, duplicated, or mismatched task/criterion evidence blocks as `objective_evidence_invalid`.

`NOT_ACHIEVED` produces `objective_not_achieved`; `INCONCLUSIVE` produces `objective_inconclusive`; missing evaluation produces `objective_evaluation_missing`. These outcomes preserve the candidate and exact evidence, keep the task out of DONE and delivery promotion, and route the discrepancy to the design/requirements owner with objective ID, plan revision/hash, affected criteria, and evidence references. They do not dispatch another implementation provider, silently amend the plan, convert the discrepancy to ordinary code remediation, or ask the founder an already answered question.

The same pure decision shall guard the coordinator, autonomous supervisor, publication/follow-up path, and external-merge reconciliation. A task already marked DONE by an older runtime cannot be published, promoted, merged, or reported complete when its attached objective decision does not pass.

Acceptance:

1. Unit and contract gates pass while one cross-component criterion fails; the task remains not delivered with `objective_not_achieved`.
2. An unknown criterion yields `objective_inconclusive`; no DONE, publication, promotion, or merge occurs.
3. Missing, malformed, stale, self-evaluated, wrong-candidate, ambiguous-plan, zero/multiple-terminal, incomplete-terminal-closure, incomplete-task-map, and mismatched-evidence cases fail closed.
4. A complete accepted plan/challenge/evaluation with all criteria PASS and exact Store evidence reaches the existing delivery gate without bypassing any provider, review, CI, or merge rule.
5. The durable decision record traces objective, plan, challenge, task/dependency IDs, candidates, contract/evidence digests, criterion results, evaluator, and final verdict.
6. Reopen/retry returns the same decision until one immutable input changes; a changed plan or candidate requires a new evaluation.
7. An already-DONE synthetic legacy task with a newly discovered failing attached objective is not published or reconciled as delivered.

## Implementation scope and duplicate prevention

The implementation shall begin with acceptance tests against current main and change production code only where those tests expose a requirement gap. It may modify the smallest necessary subset of:

- `src/stagemesh/workload_preflight.py`, `src/stagemesh/run_ready.py`, and `src/stagemesh/parallel.py` for the residual frozen-identity fence;
- existing provider command/readiness, stage-dispatch, provider-pool, review-identity, and review modules for SM-CAV-007 defects proven by focused tests;
- existing claim/execution, source-publication, approved-project-spec, planning-execution, remediation, and recovery modules for the bounded SM-CAV-008 cases;
- existing delivery-state, publication, follow-up, outbound reconciliation, integration, and autonomous-supervisor modules for SM-CAV-009 and promotion enforcement;
- `src/stagemesh/objective_governance.py` and one narrowly named objective-delivery decision module for SM-CAV-010;
- the focused tests for every touched component; and
- component validation metadata only when a newly touched production/test pair is otherwise absent from the current catalog.

Before implementation is marked ready, its governing issue and contract shall replace these categories with an exact `allowed_files` list. No implementation change may touch `docs/specs/**`, the original or post-batch audit, release/version/package metadata, unrelated UI/operator output, provider defaults, Caventra files, or workflow files except a focused StageMesh test fixture explicitly named by that contract.

Use current main implementations where they pass. Reusable draft PR #872 changes must be re-authored or cherry-picked by exact hunk onto the merged specification base, reviewed against this file, and accompanied by focused regressions. The draft branch itself must not be merged, retargeted, or treated as a passing batch. PR #871 remains deferred. Issue #811 remains the owner of the final independent governed-profile canary; this batch closes its runtime objective gate only.

## Required verification

The exact implementation head must pass:

1. all numbered acceptance tests in this file with zero live provider, network, browser, database, migration, package-install, Caventra-task, PR-write, or merge calls;
2. the existing workload-preflight, serial runner, parallel runner, planning, provider authorization, review identity, recovery, delivery, outbound lifecycle, integration, and objective-governance affected suites;
3. a synthetic composed journey covering freeze through objective-gated exact-PR merge and Store reopen at every durable cut point;
4. an explicit duplicate-side-effect assertion for provider execution, candidate, PR publication, follow-up, merge, and external-merge observation;
5. independent exact-head code-versus-spec review after all corrections;
6. attribution and repository quality checks bound to the exact implementation commit; and
7. hosted Linux and Windows CI on that same exact head.

Any unexecuted requirement is reported as NOT_VERIFIED and remains open in the matrix. Passing synthetic tests does not prove installed-host credentials, cost availability, a real browser/database/workflow, current Caventra authority, or ten-task reliability.

## Re-audit and next gate

After the implementation merges, re-audit the same 24-row matrix. A row moves to PRESENT only when its complete boundary and acceptance evidence are merged. Do not reduce PROJECT-HOLD counts by implementing runner behavior.

SM-CAV-011 may begin only after the residual SM-CAV-004 and SM-CAV-007 through SM-CAV-010 are merged and their re-audit identifies no remaining product control prerequisite. SM-CAV-011 requires separate authority for installed-host checks and any live or paid provider use. Caventra development, release regeneration, and the ten-task run remain paused until that authority and qualification exist.

## Amendment rule

After this file becomes authoritative, any change to its behavior, scope, or acceptance requires a new versioned specification file, independent exact-head review, passing hosted checks, and a new merged commit. Implementation findings may narrow an allowed-file list, but may not relax a requirement or add a new subsystem without an amendment.
