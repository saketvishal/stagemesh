# Caventra delivery authority amendment

Status: PROPOSED SPECIFICATION ONLY

Specification version: caventra-delivery-authority-amendment/2

Parent: `docs/specs/caventra-delivery-recovery-objective-v1.md`

This amendment resolves implementation ambiguities found while comparing the parent specification with the runtime. It retains residual SM-CAV-004 and SM-CAV-007 through SM-CAV-010 as the scope. The parent specification's independent exact-head review, attribution, Linux/Windows checks, merge-before-implementation, synthetic-only execution, and subsequent re-audit requirements apply to this amendment. An implementation must descend from its merge and exclude both governing documents from its allowed write scope.

## Frozen workload binding

The existing frozen workload selection contains `task_id`, `snapshot_digest`, `base_revision`, `change_id`, and `manifest_blob`. Define `workload_selection_digest` as lowercase SHA-256 of UTF-8 canonical JSON containing exactly these five fields, with sorted keys, compact separators, and no ASCII escaping. Derive it only after the shared verifier accepts the complete frozen history and current snapshot. Identical historical repetitions do not change the digest; conflicting history blocks.

An unconfigured task has a JSON null digest only if both its project has no configured canonical snapshot and its Store has no frozen selection history. Removing a snapshot or configuration never converts a previously governed task to this case.

The objective attachment projection and its receipt each add the required `workload_selection_digest` field. Their schema `version` is the JSON integer `2`; all other fields and canonicalization rules from SM-CAV-010 remain. Both the attachment digest and receipt digest include the workload-selection field. `authority_digest` continues to identify the configured accountable-approval authority and is not overloaded.

A workload identity change invalidates the attached task. The attachment action cannot change or reselect frozen workload authority: plan, baseline, contract, or accountable-authority supersession must retain the same valid workload-selection digest. A different workload needs separately authorized new-task/workload admission; this slice does not introduce an in-place reselection epoch or erase conflicting history. Unsupported attachment versions or a receipt/projection with only one of the two workload fields block as `objective_evidence_invalid`; their presence cannot fall through to the non-objective path.

Acceptance adds configured and genuinely unconfigured attachment fixtures, workload drift with unchanged contract text, removed snapshot, conflicting selection history, and supersession whose workload digest disagrees with its receipt. Store reopen recomputes every binding.

Schema-v1 objective attachments are unsupported as active attachments and as predecessors of a v2 chain. They remain historical evidence only. This amendment does not authorize automatic attachment migration or a new root that bypasses an existing attachment.

## Objective evidence references and boundary ordering

An objective criterion's existing string `evidence_refs` entry uses canonical JSON with exactly `version`, `task_id`, `candidate_sha`, `kind`, and `evidence_digest`. Version is integer 1. `kind` is an existing Store evidence kind. `evidence_digest` is lowercase SHA-256 of canonical JSON containing exactly the referenced Store row's `task_id`, `candidate_sha`, `kind`, `status`, and parsed JSON `payload`. Receipt IDs, insertion time, and row order are not part of this digest. Invalid JSON, unknown fields, duplicate references, mismatched candidate/task/kind, and ambiguous matching evidence block.

Digest equality alone is insufficient. The shared decision also applies the existing kind-specific bound-contract and successful-evidence rules, including independent review and exact integration provenance. It must not accept arbitrary evidence payloads merely because a caller can hash them. The current plan's task/criterion mapping must authorize the referenced task to support that criterion.

The shared objective decision takes an explicit code-owned boundary:

| Boundary | Completed component tasks | Attached terminal task |
| --- | --- | --- |
| Before terminal integration | Current candidate, contract, successful validation, independent review, and integration evidence | Current candidate, contract, successful validation, independent review, and exact ACHIEVED evaluation |
| Before terminal DONE, publication, promotion, merge, or completed-delivery reconciliation | Revalidate the same completed-component evidence | Additionally require its successful exact-candidate integration evidence |

The decision never manufactures the terminal task's future integration receipt. An objective criterion requiring the future publication or merge cannot be satisfied by a pre-delivery gate; such an objective remains INCONCLUSIVE until its accountable plan defines a non-circular acceptance boundary. Providers cannot rewrite that boundary.

Every plan task must be represented. Component tasks are complete before terminal delivery, and the terminal task's unique dependency closure covers them all. Legacy DONE/MERGED status does not substitute for any required evidence. Batch publication cannot transfer an attached terminal's evaluation to a different combined head.

## Provider-attempt lineage and recovery

SM-CAV-008's replacement condition means that the failed attempt produced no new durable candidate or successful stage result. It does not require the task to have no prior candidate: REVIEW necessarily starts with one, and an implementation repair may start from an earlier failed candidate. The operation key still binds that exact input candidate when present.

For an implementation attempt, a newly recorded candidate, even before its success receipt, prohibits automatic replacement until its exact provenance is reconciled. For REVIEW or planning, a successful exact stage result prohibits a duplicate provider attempt. A recorded dispatch intent without a provable terminal outcome remains unknown and prohibits replacement regardless of process death or remaining numeric allowance.

This amendment extends the parent's outer operation key with a code-owned logical role and an immutable role-input digest. Roles are exactly `IMPLEMENT`, `PLANNER`, `CHALLENGER`, `REVIEW_NORMAL`, and `REVIEW_ADVERSE`; these distinguish required workflow work, not provider-selected retry labels. The role-input digest covers the exact baseline, contract, candidate where present, and the approved plan/challenge/approval artifacts actually consumed by that role. Canonical JSON hashes use the frozen artifact digests, never mutable file timestamps. Repeated execution of the same role and inputs, including fallback or configuration changes, stays in the same operation and retains the two-start total.

A different plan digest alone cannot authorize a new operation. A changed planning input requires a durable, code-owned authorization receipt for the existing bounded revision, the one answered-request rechallenge, or the one legacy-protocol migration defined below. That receipt binds the predecessor operation, exact old and new inputs, authority, reason enum, and consumed allowance; its digest joins the new operation key. Providers cannot mint receipts or arbitrary roles. Initial normal and adverse reviews are separate required operations over the same candidate. Repair of a candidate may create a new input only through the existing task repair allowance, which this amendment does not increase. Successful initial challenge, authorized revision, and one challenge of the revised plan are distinct operations; retries of that revised-plan challenge are children of its single operation. Unknown predecessor outcomes block authorization.

The two-start limit counts started provider processes. A separately authorized deterministic tool-setup command retains its own existing single-action recovery budget and exact receipt, and does not grant another provider attempt. Provider invocation disguised as setup is forbidden. Every setup still passes the same frozen-authority and execution-ownership checks. A retry after setup consumes the sole remaining provider attempt; setup does not reset the outer lineage.

The governed path must not use the existing unknown-identity FENCE_AND_REPLACE behavior. It may preserve/fence the workspace and wait for reconciliation, but cannot start a replacement without the specified durable terminal-failure proof. Legacy policy outside this governed scope remains separate.

Acceptance explicitly covers a REVIEW retry with its original input candidate, an implementation repair with an older candidate, a candidate produced before terminal receipt, setup followed by one provider retry, provider disguised as setup, and unknown/dead process cases whose side effects cannot be proved.

Also test normal review followed by adverse review; successful challenge followed by authorized revision/rechallenge; restart before and after authorization persistence; repeated plan mutations without authorization; and provider, argument, alias, execution and claim changes. None may reset an existing operation or the separate revision allowance.

## Exact delivery policy

For the governed workload, candidate SHA, published PR head, and merged PR head must all be equal. An owner-approved descendant is still a different candidate and requires its own complete contract, validation, review, objective evaluation when attached, and publication identity. A changed head that has already merged is recorded as divergence and never accepted as delivery or upstream issue closure.

Publication binds the existing merge-policy mode, required check names, check application ID where applicable, expected base, and configured merger identity policy. Use the existing `merging.required_checks` and `merging.check_app_id` configuration and hosted-check implementations; an arbitrary green check rollup is not a substitute. Reconciliation checks that same policy on the exact candidate even when the PR head did not change. Missing policy or evidence fails closed for a governed publication; do not invent policy for an older receipt.

The current early return for an already-MERGED ledger state cannot bypass objective or exact-delivery verification. Changed-head acceptance and permissive batch-head association remain unavailable for this governed workload. No optional hosted fast-forward behavior from PR #871 is introduced.

## Answered planning questions

Free-text question/answer similarity cannot establish approved authority. Existing `kind`/`summary` findings and string `required_decisions` do not encode enough information to deterministically prove that an approved record answers a question.

Add a versioned, bounded structured decision protocol before claiming this portion of SM-CAV-004 is implemented. An approved decision schema declares a stable decision key, its requirement ID, typed value schema, applicability scope, and the question's meaning. An approved fact record binds that same key, requirement, typed value, applicability, and exact approved source revision/blob. Both schema and fact must be read from the frozen approved records; provider output cannot create or modify them.

A typed challenger request names that decision key and requirement ID. The runtime derives the displayed question from the approved schema, verifies task applicability and source authority, and checks the value against the declared type. An exact, unambiguous applicable fact produces a `revise` finding containing its frozen source binding. The existing bounded planner revision then receives one independent rechallenge for that answered request. Repetition after that allowance records a typed exhausted outcome rather than restarting planning or asking the founder the same answered question.

Unknown keys, absent values, conflicting records, stale source identities, out-of-scope applicability, or a genuine unresolved product choice remain PROJECT-HOLD with the exact request and source. Existing free-text questions remain unproven and held; keyword matching must not turn them into resolved facts. The synthetic #5 caller-supplied role-schema case exercises this general protocol using an approved schema and fact fixture, not a hardcoded issue number or phrase exception.

The strict approved JSON document has exactly `version`, `schemas`, and `facts`, with integer version 1. A schema has exactly `key`, `requirement_id`, `question`, `value_type`, and `applies_to`. A fact has exactly `key`, `requirement_id`, `value`, and `applies_to`. Applicability has exactly `change_ids` and `task_types`; both are non-empty lists, and the current frozen change and task type must match both lists. Duplicate keys within a list, overlapping conflicting records, unknown fields, and duplicate JSON object keys block. The schema and fact must identify the same requirement and applicable decision.

Allowed value types are `boolean`, `integer`, `string`, and `string_list`; booleans are not integers. Strings contain at most 1,000 Unicode code points. Lists contain at most 100 items, string-list values are non-empty and unique, and the complete canonical document is at most 64,000 characters. Decision keys and requirement/change identifiers match `[A-Za-z0-9][A-Za-z0-9_.-]{0,127}` in full; task types use the existing workload task-type enumeration. No executable values, JSON-schema extensions, unrestricted objects, regex inference, or implicit type coercion are accepted.

The JSON document must be explicitly referenced by the task contract's approved `spec_refs`. For this slice its source revision is exactly the frozen workload selection's `base_revision`; a genuinely unconfigured task uses the exact approved task baseline. An approved dependency pin for that path must agree with that revision or the decision is held as conflicting authority; this slice does not choose among pins or read a newer dependency revision. The runtime derives the literal path, full Git revision, and blob SHA from that authority; embedded self-declared provenance is not accepted. The fact digest is lowercase SHA-256 of UTF-8 JSON with sorted keys, compact separators and no ASCII escaping, containing exactly `fact` (the complete fact object), `schema` (the complete matching schema object), and `source` (exactly `path`, `revision`, and `blob_sha`). It is not computed from a mutable working-tree copy.

Planning challenge artifact version 2 adds `decision_requests`, a list of at most 100 unique objects with exactly `key` and `requirement_id`. Challenger review protocol version 3 requires this format for typed decision requests. The other field types remain unchanged, with these explicit verdict invariants superseding the old unresolved-decision rule: `needs-human-decision` requires at least one typed request or one free-text `required_decisions` entry; a typed request does not require a duplicate free-text question. `revise` requires a finding and no decision requests or free-text decisions; `accept` requires no findings, decision requests, or free-text decisions. A contradictory verdict is invalid, not an implicit acceptance.

The runtime preserves the original challenge and derives an effective decision. Any unanswered typed request or any independent free-text decision keeps PROJECT-HOLD, even if other typed requests are answered. Only when all typed requests are answered and no free-text decision remains does it derive `revise` findings with approved fact bindings and authorize the bounded revision/rechallenge. It does not silently edit the artifact's verdict or count a fact as approval. Version-1 artifacts retain their original strict schema and verdict rules; their free-text questions cannot acquire typed-fact authority. Unknown versions fail closed. Acceptance includes typed-only requests, mixed answered/unanswered requests, mixed typed/free-text decisions, and `accept` carrying requests.

An existing successful protocol-2 challenge may receive one protocol-3 migration per task/frozen workload/contract authority, regardless of receipt date or plan hash. This explicitly supersedes the old historical-cutover refresh restriction for this migration only. Migration requires unchanged valid approved inputs, a durably terminal original challenge, and no unknown active operation. It persists an authorization receipt binding the original artifact/execution, frozen authority, exact plan and new protocol before dispatching a new independent challenger. Historical artifacts and receipts remain immutable; no keys are inferred from prose. The migrated challenger must genuinely execute and produce a version-2 artifact. It is a separately authorized operation with its own initial-plus-one-failed-replacement budget, not a reset of the original operation. Reopen, repeated requests, a changed plan, failed publication, or fallback cannot mint a second migration authorization. Failed/unknown migration outcomes follow the same fail-closed recovery rules; success is reused by exact identity. A later answered-fact revision consumes the separate decision-key allowance below. Test equivalent fresh and migrated ledgers, old/new cutover dates, interrupted receipt/artifact persistence, and repeated migration attempts.

An answered-request receipt binds the request, fact digest, frozen workload identity, contract, original plan/challenge and successful challenger execution, plus the resulting revised plan/rechallenge identities when they exist. Its single independent rechallenge allowance is keyed by task, frozen workload/contract authority and decision key, so producing another plan revision does not reset that allowance. A failure to publish the revised artifact preserves the original evidence and the consumed allowance; retry reconciles the same operation rather than invoking another challenger.

This protocol permits narrowly scoped edits to the existing contract/spec-reference and planning parsers in addition to the parent's implementation categories. Each implementation contract must name those exact files and regression fixtures. Synthetic tests cover wrong keys, wrong requirement, duplicate/conflicting facts, invalid types, stale revisions, mutable-source substitution, applicable answered facts, genuinely missing choices, old protocol artifacts, and retry after receipt/artifact interruption.

## Sequencing and verification

Implement independently reviewable slices: strict external-merge reconciliation; durable dispatch intent and attempt lineage; provider/review qualification; objective attachment and decision; all runtime delivery gates; and the approved-decision protocol. Existing passing implementations remain in use, and each changed behavior begins with a failing synthetic acceptance test.

Each implementation issue and contract names exact allowed files. Its code-versus-spec review, focused tests, commit-bound quality/attribution, and Linux/Windows CI bind the exact implementation head. Runtime code and governing specification edits use separate pull requests. A component slice is not a closure claim for its whole requirement.

After all parent and amended requirements pass the composed synthetic journey, repeat the original 24-row capability audit. SM-CAV-011 installed-host and ten-varied-task qualification remains a subsequent separately specified gate. A green unit suite or one merged repair is not evidence that StageMesh development or Caventra readiness is complete.
