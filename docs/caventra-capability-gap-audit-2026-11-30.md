# Caventra workload vs StageMesh capability audit — 2026-11-30

Status: **COMPLETE READ-ONLY AUDIT**

This audit freezes the current Caventra implementation/spec workload and compares it with StageMesh main at c814b3835e7c52d4d08f7216e9844fff6a859884 (merge of [PR #873](https://github.com/saketvishal/stagemesh/pull/873)). It is the prerequisite analysis requested before more StageMesh remediation or Caventra implementation. It does not dispatch a Caventra task, call a paid provider, run the ten-task qualification, or modify Caventra product code.

The result is not “StageMesh is missing everything.” Major lifecycle components exist. The blocking problem is that the whole Caventra queue is not yet admitted and qualified as one computed system. Three verified product gaps remain on StageMesh main: there is no queue-wide pre-dispatch workload scanner, delegated-parent/child admission is not modeled, and objective verdicts are not connected to delivery. Several other controls are implemented but incomplete for this workload or exist only in stale draft PRs.

## Inspection identity and source order

| Item | Inspected authority |
| --- | --- |
| StageMesh baseline | main c814b3835e7c52d4d08f7216e9844fff6a859884 |
| Canonical original workload | [Caventra #226](https://github.com/Accordmore/caventra/issues/226), the 70 implementation/spec pair table |
| Program/readiness authority | [Caventra #147](https://github.com/Accordmore/caventra/issues/147), [#128](https://github.com/Accordmore/caventra/issues/128), live task issues and approved exact pins |
| Current scope inventory | Caventra main implementation-files.json records, [PR #263](https://github.com/Accordmore/caventra/pull/263) validation and parent/child trace |
| Queue semantics | [Caventra PR #258](https://github.com/Accordmore/caventra/pull/258) |
| Governed lifecycle | [StageMesh #811](https://github.com/saketvishal/stagemesh/issues/811), merged [audit PR #814](https://github.com/saketvishal/stagemesh/pull/814), approved sdd-authority-0 baseline |
| Operations qualification | Caventra #128 and StageMesh Founder Hands-Off evidence |
| Open StageMesh candidates | [#866](https://github.com/saketvishal/stagemesh/pull/866), [#870](https://github.com/saketvishal/stagemesh/pull/870), [#871](https://github.com/saketvishal/stagemesh/pull/871), [#872](https://github.com/saketvishal/stagemesh/pull/872) |

Authority order used in conflicts: live owning issue and accepted exact pin; current main manifest; accepted decision/program record; historical tracker wording; label. A ready/blocked label is a projection, not authority.

## Inventory and count method

### Original 70 pairs

The “All 70 implementation tasks” table in Caventra #226 was parsed as 70 distinct implementation issue/spec issue pairs. Every live implementation issue and every current main implementation-files.json path derived from its OpenSpec change was read.

Results:

| Measure | Count | Method and caveat |
| --- | ---: | --- |
| Original implementation/spec pairs | 70 | Exact #226 table rows; no program markers counted |
| Direct atomic manifests | 38 | Manifest has concrete files; scope field absent |
| Delegated parent manifests | 31 | Manifest declares delegated scope and child slugs |
| Planning-only manifests | 1 | No product implementation scope; #138 |
| Child scopes under the 31 delegated parents | 83 | Sum of child arrays, not executable issue count |
| Manifests present and valid JSON | 70 / 70 | Read from current Caventra main |
| Wildcards in current manifest file entries | 0 | Historical issue-body wildcards were not treated as current scope |
| Original issue class: FEATURE | 50 | Live task metadata |
| INFRA | 8 | Live task metadata |
| TEST plus FEATURE/TEST | 6 | Five TEST and one FEATURE/TEST |
| SECURITY | 4 | Live task metadata |
| DESIGN | 1 | Live task metadata |
| RELEASE | 1 | Live task metadata |

The issue-body surface classification is overlapping, because one task may touch more than one surface: 52 backend/contracts, 16 web/UI, 10 evaluation/release, 13 docs/operations, four database/migration, one workflow, one domain-pack and one other. It is a coverage view, not a denominator.

### Full current active specification tree

Caventra PR #263 provides the repository-wide validation denominator, which is larger than the original 70:

| Active change shape | Count |
| --- | ---: |
| Direct atomic changes | 42 |
| Delegated parent changes | 33 |
| Planning-only changes | 2 |
| **Total active changes** | **77** |
| Proposed child changes under delegated parents | 89 |
| Traced acceptance scenarios | 339 |

The difference from the original 70 is four additional direct changes, two additional delegated programs (#233 LAW-01 and #249 WSP-01), and one additional planning-only change. The 89 child drafts equal the original 83 plus three LAW-01 children and three WSP-01 children.

Only five child scopes currently have distinct implementation issues: #260 and #261 under #6, and #273, #275 and #277 under #233. The four #4 child scopes are historical split references after the accepted parent implementation. The remaining 80 child drafts across 30 delegated parents are not executable tasks. Their absence is a **PROJECT-HOLD**, not a StageMesh failure and not permission to run the parent.

### Current live work classification

| Work | Current classification | Reason |
| --- | --- | --- |
| #4 and #138 | Accepted/completed | Product implementations merged; neither closes the broader operations gate |
| #5, #43, #205 and #270 | Ready in owning records | Atomic, exact scope, applicable predecessors clear; dispatch is paused by the founder’s audit-first direction recorded in the working conversation |
| #260 | PROJECT-HOLD | Depends on accepted #270 |
| #261 | PROJECT-HOLD | Depends on accepted #260 |
| #273, #275, #277 | PROJECT-HOLD | LAW-01 amendment PR #271 still needs independent review, acceptance, merge and new exact pins; later children also depend on earlier ones |
| #7 and #8 | PROJECT-HOLD | Explicit founder holds |
| 80 unactivated child drafts | PROJECT-HOLD | No executable child issue/pin/contract; parent trackers must not be dispatched |
| Remaining ordinary task graph | PROJECT-HOLD | Accepted implementation predecessors, shared-file order, specialist/artifact/release decisions, or explicit owner holds are not StageMesh defects |

The older #226 “1 completed, 2 supervised, 1 predecessor-cleared, 2 founder-held, 64 gated” sentence is a historical snapshot. Live owning issues and accepted integrations supersede it.

## Capability status definitions

- **PRESENT**: implemented on StageMesh main and connected to the normal governed path.
- **PARTIAL**: a component exists, but Caventra-wide composition, effective configuration, task-type coverage or real operational proof is incomplete.
- **MISSING**: current source/evidence shows the required product control is absent.
- **PROJECT-HOLD**: Caventra work is correctly blocked by project authority, dependency, scope activation, specialist review or release conditions; this is not a runner defect.

## Capability matrix

| Capability required by Caventra | Status | Evidence and exact boundary |
| --- | --- | --- |
| Governed SDD profile with approved plan, independent challenge, accountable approval, independent review and PR-only delivery | PRESENT | Accountable approval shipped in [PR #824](https://github.com/saketvishal/stagemesh/pull/824); governed-sdd profile in [PR #825](https://github.com/saketvishal/stagemesh/pull/825). Profile cannot silently weaken the named gates. |
| Exact provider command readiness for IMPLEMENT and REVIEW | PRESENT | [PR #873](https://github.com/saketvishal/stagemesh/pull/873) binds receipts to stage arguments and resolved executable. CI passed Linux, Windows and attribution. |
| Isolated task worktrees, exact candidate, diff quarantine, tracked quality and agent policies | PRESENT | Existing #767/#766/#768 controls are on main; scope is enforced when the task contract is exact. |
| Independent/adverse ordinary review | PRESENT | Reviewer cannot equal implementer; unavailable independent review holds. This does not substitute for a qualified legal/security/artifact decision. |
| PR-only publication and reconciliation after an external merge | PRESENT | PR-only governed profile plus [PR #862](https://github.com/saketvishal/stagemesh/pull/862). Branch protection itself remains external. |
| Full-queue read-only inventory before dispatch | MISSING | StageMesh has no command that consumes all Caventra active changes/issues and emits direct/delegated/planning-only, task-type and capability classifications before coding. Today the gap is discovered through windows and issue-by-issue failures. |
| Computed readiness from current issue pair, accepted implementation predecessors, exact pin ancestry, manifest and explicit holds | PARTIAL | Main includes source and stale-dependency repairs, but Caventra #128 records false #205/#198 and planning/source disagreement. [PR #870](https://github.com/saketvishal/stagemesh/pull/870) is the current owner and is draft on an old base. |
| Direct atomic implementation-files.json ingestion and issue/contract equality | PARTIAL | StageMesh can enforce a frozen exact contract, but no queue-wide native reconciliation proves every Caventra issue, manifest operation and contract match before selection. |
| Delegated parent/child admission | MISSING | Main does not model Caventra’s delegated parent schema. Required behavior is to exclude parent trackers, admit only materialized/approved children, preserve child dependencies and require parent integration acceptance. |
| Approved-pin and planning evidence use one authority path | PARTIAL | Governed planning is present, but Caventra #128 records that source reconciliation accepted a pin while the planning gate rejected it. #870/#872 contain candidate repairs; neither is merged. |
| TypeScript/Node exact named test acquisition | PARTIAL | Generic language gates exist; the explicit Node 24/TypeScript named-test and authorized hosted-workflow behavior is in draft #870. |
| Python/API task execution | PRESENT as a component | Python validation, isolated dependencies and project-local environment recovery exist. Real Caventra queue proof remains under #128. |
| UI/browser candidate evidence | PARTIAL | Exact-candidate, loopback-only accountable browser evidence shipped through #852–#860. No Caventra-wide UI qualification or ten-task sample proves the composed path. |
| Workflow-file task authorization and exact hosted evidence | PARTIAL | #43 supplies exact workflow acceptance. Reusable hosted workflow consumption is part of draft #870 and current operational proof is still open. |
| Multi-package/shared-file sequencing | PARTIAL | Dependency-aware scheduling and isolated worktrees exist (#88), but the Caventra shared-file order and accepted-base recheck have not been qualified across the queue. |
| Database/migration environment and setup recovery | PARTIAL | Arbitrary validation and recovery components exist. Disposable PostgreSQL profile, transaction-before-migration order, setup acquisition and restart have not been proven as one StageMesh path. |
| Planning finding classification: answerable spec fact vs genuine owner decision | PARTIAL | Bounded revise/rechallenge exists. Caventra #128 records a specified #5 role-schema fact being escalated as a human decision. #870/#872 own the reusable correction. |
| Crash/restart, durable block and exact-artifact recovery | PARTIAL | Components and the installed-wheel synthetic journey are strong; draft #872 owns additional verified-pin/source-refresh/repeated-repair behavior. Caventra #128 still lacks real timeout/restart/idempotency evidence. |
| Objective-level outcome blocks DONE | MISSING | objective_governance.py exists, but current coordinator/run-ready/validation code does not consume its verdict. This is SDD-GAP-003 under open #811. |
| Qualified specialist/owner decision boundaries | PROJECT-HOLD | StageMesh must preserve them and report the exact missing decision. It must not invent legal, security, release or founder acceptance. |
| Actual owner-host installation, current provider sessions, permissions and cost evidence | PARTIAL | Synthetic/CI checks exist, including #873. Caventra #128 requires proof on the installed runtime and current configuration. |
| Ten varied real tasks and hands-off reliability | PARTIAL | Streak tooling and earlier observations exist, but the formal gate is 0/10. No ten-task run was started in this audit. |
| Release/package after remediation | PARTIAL | Draft [PR #866](https://github.com/saketvishal/stagemesh/pull/866) is based on an old main and cannot be the release candidate until the audit-owned gaps and qualification are resolved. |
| Caventra dependency, pin, specialist, founder and release holds | PROJECT-HOLD | These are classified separately and must never be turned into generic StageMesh capability failures. |

## Consolidated StageMesh requirements and acceptance tests

The order below is dependency order. A later gate cannot compensate for a missing earlier gate.

### SM-CAV-001 — immutable queue snapshot

Before any implementation provider call, StageMesh shall read one exact Caventra base revision and produce an immutable queue snapshot covering every active implementation change, live owning issue, exact approved pin, implementation manifest, task shape and declared dependency.

Acceptance:

1. The fixture reproduces 77 active changes as 42 direct, 33 delegated and two planning-only.
2. It reproduces 89 child drafts and 339 traced scenarios.
3. An unpaired issue, missing manifest, malformed operation, duplicate mapping or count drift blocks the snapshot.
4. Labels and cached ledger state are recorded but do not override authority.

### SM-CAV-002 — authority and pin reconciliation

One shared verifier shall feed source selection, governed planning, resume, review and promotion.

Acceptance:

1. A closed/DONE spec issue clears only when its exact approved pin is an ancestor of the selected base and the reciprocal task/spec relationship is valid.
2. A spec issue is never treated as an accepted implementation predecessor.
3. A stale prose status or conflicting label cannot make work ready or blocked.
4. The #205/#198 metadata shape and the published formats recorded in #128 resolve identically in source and planning.
5. Unapproved, unmerged, cancelled or superseded revisions remain blocked.

### SM-CAV-003 — delegated scope semantics

A delegated parent is a non-executable integration tracker. Only a child with a live implementation issue, accepted exact pin, atomic manifest and satisfied child dependencies can enter the coding queue.

Acceptance:

1. All 33 delegated parents are excluded from implementation dispatch.
2. The five materialized children are classified independently.
3. The 80 draft-only children are reported PROJECT-HOLD without creating issues or contracts.
4. #4 remains an accepted historical exception and is not reopened.
5. Parent acceptance waits for all required children and the parent integration checklist.
6. WSP-01 and LAW-01 cannot be dispatched at the parent level.

### SM-CAV-004 — governed planning without false founder escalation

Planning and challenge shall consume the same frozen authority snapshot as admission. Reviewers may escalate only an unresolved choice absent from the approved records.

Acceptance:

1. Missing/stale/falsified plan, challenge, approval, pin or authority digest blocks before implementation.
2. The #5 caller-supplied role schema is revised from the approved spec without a founder question.
3. A real unresolved owner decision returns a typed PROJECT-HOLD with source and exact question.
4. Planner, challenger, approver, implementer and final reviewer separation remains enforced.
5. Resume revalidates every digest and never silently amends authority.

### SM-CAV-005 — exact scope and shared-file order

StageMesh shall bind candidate work to current manifest paths and operations, issue scope, accepted base and shared-file predecessor order.

Acceptance:

1. Direct atomic manifests with zero wildcard paths produce strict contracts.
2. Missing, extra, renamed, symlinked, binary or wrong-operation paths fail before promotion.
3. A candidate cannot modify its spec, approval or policy evidence.
4. Two tasks owning a shared file cannot run concurrently unless the approved graph explicitly allows it.
5. Each successor rebases/replans on the accepted predecessor without widening scope.

### SM-CAV-006 — task-type capability preflight

The queue snapshot shall prove a runnable validation/evidence plan for every admitted task before coding. It must cover TypeScript, Python, UI, workflow, multi-package, data/migration and recovery tasks.

Acceptance matrix:

| Type | Required positive case | Required negative case |
| --- | --- | --- |
| TypeScript/Node | Exact named Node 24 test and aggregate checks run on candidate | Missing script/package edit cannot be invented; skipped/cancelled test fails |
| Python/API | Project-local environment and exact focused + repository gates run | Ambient/global dependency or wrong checkout fails |
| UI | Exact candidate served loopback-only; required viewports/routes and hashes reviewed independently | Missing/wrong/stale capture fails and never becomes PASS |
| Workflow | Authorized workflow and exact candidate job/step evidence are read | Unauthorized workflow edit, merge-preview substituted for head, or skipped check fails |
| Multi-package | All affected package gates plus aggregate repository checks run | Passing one package while another affected gate fails blocks |
| Data/migration | Disposable approved database profile; transaction/migration order and rollback/restart run | Live/nonlocal endpoint, missing setup or unbounded destructive operation fails |
| Recovery | Interruption after planning, implementation and validation resumes same identities | Changed spec/base/candidate or uncertain process ownership blocks |

### SM-CAV-007 — provider and review qualification

Acceptance:

1. Strict preflight validates current IMPLEMENT and REVIEW commands using #873 semantics.
2. Same-provider or same-actor self-review cannot pass.
3. Provider cancellation, partial output or unavailable independent review holds.
4. A task that requires a qualified specialist or owner decision remains PROJECT-HOLD; an ordinary model review cannot satisfy it.
5. Provider permission, session, cost/usage availability and skipped evidence are recorded honestly.

### SM-CAV-008 — durable execution and recovery

Acceptance:

1. Claim, task, repository, base, worktree, plan, approval, candidate, validation, review and PR identities survive restart.
2. Timeout/restart is idempotent and cannot duplicate a candidate, PR or provider call.
3. Source refresh preserves genuine holds and re-evaluates stale evidence once.
4. Repeated failed repair stops with a typed owner, rather than looping or asking the founder to operate the runner.
5. Fresh install and existing ledger with a stale spec dependency reach the same classification.

### SM-CAV-009 — PR, CI and merge delivery

Acceptance:

1. Publication is PR-only for the Caventra governed profile.
2. Review and hosted checks bind to the exact candidate head; merge-preview evidence is labeled as such.
3. External merge reconciliation proves head/base ancestry and records the accepted merge.
4. A failed/skipped/missing check, stale review or changed head blocks promotion.
5. Hosted fast-forward mode in #871 is optional and not required for the first qualified Caventra batch.

### SM-CAV-010 — objective acceptance

Acceptance:

1. Unit/contract-green with a failed cross-component objective yields NOT_DELIVERED.
2. NOT_ACHIEVED or INCONCLUSIVE blocks DONE and PR promotion when an objective is attached.
3. The discrepancy is routed to a design/requirements owner; implementation does not silently change the spec.
4. Objective, requirements, child tasks, candidates, tests and final verdict are traceable.
5. This closes only the runtime portion of SDD-GAP-003; #811 still requires independent canary evidence.

### SM-CAV-011 — host and varied-task qualification

After SM-CAV-001 through SM-CAV-010 pass in synthetic fixtures, run the current installed runner and then the ten-task qualification. The required varied set is:

1. TypeScript atomic task.
2. Python/API task.
3. UI/browser-evidence task.
4. Authorized workflow task.
5. Multi-package/shared-dependency task.
6. New evidence requiring plan revision.
7. Reviewer outage and alternate reviewer.
8. Interruption after validation and safe resume.
9. Source refresh failure and recovery.
10. An unseen task while an unrelated owner hold remains; eligible work continues.

Each task requires exact issue/pin/manifest/base/candidate/validation/review/CI/PR/recovery evidence. Any founder operational intervention resets the hands-off streak. No paid or live Caventra provider run is authorized by this document.

## Existing ownership and duplicate prevention

| Gap or requirement | Existing owner | Disposition |
| --- | --- | --- |
| Governed profile composition, objective gate and canary | StageMesh [#811](https://github.com/saketvishal/stagemesh/issues/811) | Reuse; do not create another SDD framework |
| Accountable approval | [PR #824](https://github.com/saketvishal/stagemesh/pull/824), profile [#825](https://github.com/saketvishal/stagemesh/pull/825) | PRESENT; regression only |
| Source/pin/planning/test acquisition | Draft [PR #870](https://github.com/saketvishal/stagemesh/pull/870) | Rebase/split on current main; do not duplicate |
| Verified provenance, repeated workflow repair, stale governed planning recovery | Draft [PR #872](https://github.com/saketvishal/stagemesh/pull/872) | Rebase only after the admission batch |
| Optional hosted merging | Draft [PR #871](https://github.com/saketvishal/stagemesh/pull/871) | Defer; PR-only is sufficient |
| Stage command readiness | Merged [PR #873](https://github.com/saketvishal/stagemesh/pull/873) | PRESENT |
| Dependency-aware scheduling | StageMesh [#88](https://github.com/saketvishal/stagemesh/issues/88) | Reuse scheduler; add Caventra admission proof |
| UI fidelity/evidence substrate | StageMesh [#505](https://github.com/saketvishal/stagemesh/issues/505), PRs #852–#860 | Reuse; qualify with current task |
| No-Codex/recovery behavior | StageMesh [#798](https://github.com/saketvishal/stagemesh/issues/798) and current recovery code | Reuse; real composition still under #128 |
| Caventra operational proof | Caventra [#128](https://github.com/Accordmore/caventra/issues/128) | Evidence owner; not product-code owner |
| Caventra backlog and pin truth | Caventra [#147](https://github.com/Accordmore/caventra/issues/147), [#226](https://github.com/Accordmore/caventra/issues/226) and live issues | Project authority |
| Queue semantics | Caventra [PR #258](https://github.com/Accordmore/caventra/pull/258) | Consuming-project contract |
| Exact scope and child decomposition | Caventra [PR #263](https://github.com/Accordmore/caventra/pull/263) | Project authority; StageMesh must consume, not rewrite |
| LAW-01 portability and pins | Caventra draft [PR #271](https://github.com/Accordmore/caventra/pull/271) | PROJECT-HOLD until accepted |
| Release candidate | StageMesh draft [PR #866](https://github.com/saketvishal/stagemesh/pull/866) | Regenerate after remediation and qualification |
| Queue-wide workload scanner | **No current StageMesh owner found** | New narrow spec/issue required under #811 after this audit |
| Delegated parent/child admission | **No current StageMesh owner found** | New narrow spec/issue required; consume Caventra PR #258/#263, do not fold into a parent mega-task |

## Next implementation batch — only after this audit is accepted

Name: **Caventra admission and capability preflight**.

This is one bounded StageMesh batch; it does not implement Caventra.

1. Create a narrow specification under #811 for SM-CAV-001 through SM-CAV-006 only.
2. Rebase and split the reusable portions of draft #870 onto current main c814b383 without carrying stale release or hosted-merge changes.
3. Add the two currently unowned controls: queue-wide snapshot/reconciliation and delegated parent/child admission.
4. Run the full 77-change/89-child synthetic Caventra metadata fixture with zero provider calls.
5. Prove the seven task-type preflight rows, including negative cases, before any Caventra pickup.
6. Independently review the exact head and merge only with current Linux, Windows and attribution checks.
7. Re-audit the matrix. Only then schedule the second batch for #872 recovery/provenance and SDD-GAP-003 objective wiring.
8. Do not refresh #866 or start Caventra/ten-task delivery until both batches and installed-host preflight pass.

Exit criteria for this first batch are deterministic: the entire workload is classified in one run; no delegated parent can dispatch; every admitted atomic child has one exact pin, manifest, dependency result, scope and runnable validation plan; and no task first reveals a missing StageMesh capability after implementation has started.

## Final disposition

The audit is complete. StageMesh main is strong enough to reuse, but it is **not yet qualified to start the Caventra development wave**. The next work is the bounded admission/preflight batch above, not another Caventra task and not another broad architecture rewrite. Caventra project holds remain separate and preserved.
