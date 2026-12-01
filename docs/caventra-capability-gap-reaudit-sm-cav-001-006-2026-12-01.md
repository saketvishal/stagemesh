# Caventra capability gap re-audit after SM-CAV-001 through SM-CAV-006

Re-audit date: 2026-12-01

StageMesh main: `11c22f333660612422e5e32f36ad2272379641fa`

Authority and implementation:

- admission specification v1: PR #876;
- narrow integration amendment v2: PR #878, merge `21602692fda2de7ffa617c116052accb7c3f0335`;
- implementation: PR #877, merge `11c22f333660612422e5e32f36ad2272379641fa`;
- exact reviewed implementation head: `2f5a057a3d0b95d6e1f5c480fcc4aaef982aed9f`;
- exact implementation tree: `976733644ddfb97a1f0fc2949ba68f028d659ba1`; and
- exact-head CI: run 46554908207, with attribution, Linux complete regression, and Windows platform regression successful.

This is a component re-audit, not Caventra pickup authority. No Caventra task, provider, browser, workflow, database, migration, ten-task qualification, release, or product-code change ran in this batch.

## Counting method

The denominator remains the 24 capability rows in `docs/caventra-capability-gap-audit-2026-11-30.md`. A row moves to PRESENT only when the merged behavior and its acceptance evidence close the complete boundary described by that row. Structural preflight does not count as host execution, provider qualification, or ten-task proof. PROJECT-HOLD rows remain separate from product gaps.

| Status | Before | After | Change |
| --- | ---: | ---: | ---: |
| PRESENT | 6 | 10 | +4 |
| PARTIAL | 13 | 11 | -2 |
| MISSING | 3 | 1 | -2 |
| PROJECT-HOLD | 2 | 2 | 0 |
| Open product capability gaps | 16 | 12 | -4 |

The earlier 16 open gaps were distinct matrix rows, not the number of implementation tickets. This batch closes four rows completely and materially advances eight other rows without prematurely calling them closed.

## Matrix transitions

| Capability row | Before | After | Exact reason |
| --- | --- | --- | --- |
| Full-queue read-only inventory before dispatch | MISSING | PRESENT | The provider-free workload snapshot classifies the complete 77-change/89-child/339-scenario fixture in one run and emits deterministic counts, identities, holds, task types, manifest blobs, and typed global failures. |
| Computed readiness from issue pair, predecessors, pins, manifest and holds | PARTIAL | PRESENT | One reconciler now verifies exact source revisions/body digests, reciprocal task/spec bindings, structured accepted pins, pin ancestry, implementation dependencies, manifests, authority states, and explicit holds before selection. |
| Direct atomic manifest ingestion and issue/contract equality | PARTIAL | PRESENT | Direct manifests bind literal create/modify/delete operations; the complete effective contract write scope must equal the manifest; candidate operations are checked against the exact base. |
| Delegated parent/child admission | MISSING | PRESENT | Delegated parents and planning-only records are non-executable; active, registered-held, historical, and draft children have disjoint strict semantics and the complete fixture proves 2/3/4/80. |
| Approved-pin and planning evidence use one authority path | PARTIAL | PARTIAL | Candidate/selection state carries the exact snapshot, base, change, and manifest identity; serial and parallel planning paths freeze it durably and contract binding rejects missing or changed identity. A valid workload mutation immediately after freeze can still reach contract creation and governed auto-planning before binding revalidates that identity, so an exact pre-planning fence remains required. |
| TypeScript/Node exact named test acquisition | PARTIAL | PARTIAL | Exact `node --test TARGET`, aggregate gate, target, and command grammar are now derived without execution. Node 24 host identity and real Caventra execution remain for host qualification. |
| UI/browser candidate evidence | PARTIAL | PARTIAL | Exact-candidate/loopback/route/viewport/hash/independent-review descriptors are structurally checked, but hosted browser evidence and a real varied task remain unexecuted. |
| Workflow-file authorization and exact hosted evidence | PARTIAL | PARTIAL | Authorized workflow, exact PR head, job, and step are derived from the base; no hosted Caventra workflow was run. |
| Multi-package/shared-file sequencing | PARTIAL | PARTIAL | Package dependency order, all affected package descriptors, aggregate gate, and shared-writer dependency order are preflighted; accepted-base replan/rebase behavior remains to be qualified. |
| Database/migration environment and setup recovery | PARTIAL | PARTIAL | Disposable loopback profile, transaction scope, migration/rollback/restart descriptors, and dangerous argument refusal are structural only; no database was started. |
| Planning finding classification | PARTIAL | PARTIAL | Frozen structured authority prevents stale or held work from reaching planning and exposes exact project holds; an executed bounded revise/rechallenge case using the approved #5 fact remains unqualified. |
| Crash/restart, durable block and exact-artifact recovery | PARTIAL | PARTIAL | Frozen workload identity survives a store reopen and binding revalidates it; full claim/candidate/review/PR recovery remains SM-CAV-008 work. |

All other rows retain their prior status. In particular, objective-level acceptance remains the one MISSING row; provider/host evidence, ten-task reliability, and release readiness remain PARTIAL; the two Caventra decision/dependency rows remain PROJECT-HOLD.

## Requirement disposition

| Requirement | Component result | Remaining boundary |
| --- | --- | --- |
| SM-CAV-001 immutable queue snapshot | PASS | None at component boundary |
| SM-CAV-002 authority and pin reconciliation | PASS | Real installed-host source refresh belongs to qualification |
| SM-CAV-003 delegated scope semantics | PASS | Parent project integration acceptance remains a project responsibility |
| SM-CAV-004 governed planning input | PARTIAL | Revalidate the frozen workload identity before contract creation, governed planning, claim acquisition, or provider readiness; add serial and parallel post-freeze mutation regressions |
| SM-CAV-005 exact scope and shared-file order | PASS | Accepted-base multi-task journey belongs to SM-CAV-008/011 |
| SM-CAV-006 task-type capability preflight | PASS | Structural feasibility is not execution; all seven real paths belong to SM-CAV-011 |

## Evidence summary

- independent exact-head implementation review: PASS after all earlier rejected heads remained unmerged;
- required workload/serial/parallel focused suite: 131 passed;
- expanded affected regressions: 322 passed;
- complete synthetic denominator: 77 active changes, 89 children, 339 scenarios;
- child states: two active direct, three registered project holds, four historical, 80 draft;
- repository quality: Ruff/static, added-file complexity, strict mypy, Vulture, and attribution passed; and
- hosted exact-head attribution/Linux/Windows CI passed.

## Next ordered batch

The next bounded specification shall cover the residual SM-CAV-004 boundary plus SM-CAV-007 through SM-CAV-010 only:

1. exact frozen-identity revalidation before contract creation, governed planning, claim acquisition, or provider readiness, including post-freeze mutation cases;
2. provider and independent-review qualification, preserving specialist/owner holds;
3. durable execution/recovery across claim, plan, candidate, validation, review, and PR identities;
4. exact-head PR/CI/merge reconciliation; and
5. objective verdict wiring so NOT_ACHIEVED or INCONCLUSIVE blocks DONE/promotion.

It shall split and rebase only reusable parts of draft PR #872 and the objective runtime portion already owned by #811. Optional hosted fast-forward work in #871, release PR #866, Caventra product changes, live/paid providers, and SM-CAV-011 ten-task qualification remain out of scope.

After the residual SM-CAV-004 repair and SM-CAV-007 through SM-CAV-010 merge and pass their own re-audit, SM-CAV-011 shall perform installed-host and ten-varied-task qualification. Caventra development remains paused until that final qualification proves the remaining PARTIAL rows.
