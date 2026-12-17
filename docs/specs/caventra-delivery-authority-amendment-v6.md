# Single-use implementation recovery after a corrected infrastructure defect

Status: PROPOSED SPECIFICATION ONLY

Specification version `caventra-delivery-authority-amendment/6`

This amends [SM-CAV-008](caventra-delivery-recovery-objective-v1.md#sm-cav-008-durable-execution-and-bounded-recovery) and the operation-lineage rules in [amendment 2](caventra-delivery-authority-amendment-v2.md) for one exceptional recovery after a verified StageMesh infrastructure defect. The parent specification's independent exact-head review, attribution, Linux and Windows checks, and merge-before-implementation rules apply. The implementation must descend from the merged amendment and exclude governing specification files from its write scope.

## Eligibility

The exception applies to an exhausted, initial `IMPLEMENT` operation with exactly two consumed attempts and no retained candidate. An ordinary operation still has at most two provider starts. A successor has one reserved provider start and cannot have another infrastructure-recovery successor. Ordinary validation and candidate-scoped repair remain subject to their existing gates. Running out of time, quota, or provider capacity does not establish a StageMesh defect.

StageMesh must check all of the following before authorizing a successor:

- Each predecessor attempt must independently have a durable terminal failure and no candidate. An unknown outcome for either attempt, inconsistent receipts, or any unresolved process or delivery side effect blocks recovery. At least one attempt must be bound to independently verified evidence of the same StageMesh infrastructure defect addressed by the correction. A distinct failure on the other attempt keeps its original classification.
- The correction is independently reviewed and qualified on the exact source. The reviewed evidence binds the affected execution and its terminal receipt to the diagnosed defect, the correcting source and the exact regression receipt that reproduces the failure on affected source and passes on corrected source. The recovery authorization must bind the reviewed evidence digest, which covers all these identities. The running source must be verified to carry the qualified correction. An operator label, arbitrary file, or provider assertion is insufficient.
- The task, repository, workload identity where configured, baseline, contract, planning spec, accepted challenge and accountable approval still resolve to the same exact identities as the predecessor. The native claim, workspace, authorization and provider eligibility checks still apply. A retained candidate is handled by existing candidate recovery.
- A current, accountable recovery authorization binds the exact predecessor operation, correction evidence and versioned recovery policy to those inputs. Use the current accountable authority configured in `planning_gate.approval_authority` and bind its existing policy digest. The existing durable provider-operation authorization record must carry the recovery decision and evidence digest. Projects without accountable authority cannot use this exception. A provider, a reused planning approval alone, or a free-form retry request cannot issue this authorization. Do not add an approval authority or a required GitHub reviewer.

## Reservation and replay

StageMesh must use the native provider dispatcher and existing transaction boundary. Recheck the current authority, existing holds, predecessor history, lack of candidate, and ownership inside the reservation boundary. A live or unresolved prior owner, competing claim, or ambiguous evidence blocks publication. The successor's own valid claim passes the ordinary ownership checks. No provider invocation occurs before its dispatch intent is durable.

Bind the successor to the predecessor and its recovery authorization by an immutable digest. Make authorization consumption and successor reservation atomic. Before reservation, retrying an interrupted eligibility check has no side effect. After reservation, replay uses the already consumed authorization and the existing durable intent and terminal rules. Restart, duplicate requests, a changed claim, a changed provider or an independent failure must never mint another successor or another attempt. An unknown outcome continues to fence replacement.

Retain both original reservations and all approval, operation and execution receipts. Record the successor authorization, predecessor identity, causal evidence and decision in the existing ledger. Preserve current validation, scope, independent normal and adverse review, and draft-only delivery rules.

## Acceptance

Use deterministic synthetic providers and a disposable ledger. Demonstrate two exhausted terminal attempts with distinct causes, one corrected StageMesh defect, and one authorized successor that passes through ordinary candidate validation and both independent reviews to draft delivery. Assert that the original rows and digests are unchanged and that replay after a store reopen cannot produce another provider dispatch or draft.

Verify refusal for absent or stale authority, missing or mismatched defect evidence, unfixed runtime source, a timeout alone, changed approved inputs, candidate presence, active or unclear ownership, missing or conflicting terminal evidence, a duplicate authorization, concurrent reservation, a terminal successor failure, and a successor whose outcome remains unknown after dispatch. Exercise restart before and after the atomic reservation and show that the unknown outcome fences every subsequent dispatch.

Preserve the complete existing protected regression and capability suites. Record exact source, policy and evidence identities, independent review and required Linux and Windows results before applying the amendment to a live task.
