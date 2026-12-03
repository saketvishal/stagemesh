# Governed CLI identity for issue 907

Status: founder-approved direction, pending independent challenge and merge. This draft proposes an amendment to SM-CAV-007. Qualification and release remain pending.

Source baseline: StageMesh main `03328700f1ff9b5b0d3d25718312667d44190854`, tree `6b7a7864fc6f2319070c002c5b323f2aade0463b`.

## Observed provider evidence

- Codex 0.166.0 reported ChatGPT sign-in with no canonical user ID. The side-by-side 0.172.0 build reported a canonical user ID through `account/read` on local stdio. This observation covers app-server account metadata only.
- One first-party subscription Claude run returned the selected model and succeeded. A separately approved synthetic retry delivered one `api_request` event to a local-only receiver. The event matched the CLI result session and contained an account identifier, request identifier, and model. Only field-presence and correlation results were reported.

## Lifecycle decision that needs review

SM-CAV-007 currently requires refusal before a protected provider process starts. Codex app-server needs a process for identity initialization before an execution turn can be authorized. Allow only the approved app-server entry point to perform an identity-only handshake before applying the same-actor rule. Before process launch, validate stage readiness, exact command, authority, workspace ownership, and the existing operation budget. Launch in a neutral working directory and deny project instructions, tools, prompts, thread creation, and task outputs during the handshake. Do not accept a fallback account or backend.

Use the existing operation reservation before launch and bind the child identity to that reservation as soon as it starts. A started app-server child consumes one of the existing two attempts even if the identity check refuses the turn. An identity refusal can produce a terminal failure only after process cleanup is confirmed. A crash or ambiguous process start retains unresolved ownership and blocks a replacement. Only the existing provable `NOT_STARTED` condition can refund the reservation. Hold the same process and intent across the handshake and task turn. Revalidate account, command, and reviewer independence before opening the task thread or sending a turn. Stop before accepting a candidate on any observed account or backend change, and record a durable terminal disposition. The independent challenge must review the launch-to-bind interruption case and whether project settings can send instructions or start tools before the handshake completes.

For approved app-server mode, persist a command-readiness record before starting the child and bind it to the exact role, operation intent, stage command fingerprint, and current authority. Command readiness carries no actor-qualified PASS. Codex `userId` identifies the actor. Canonical qualification also requires the effective provider and backend and any account or workspace binding required by the governed authority. Missing evidence keeps the command ineligible. Persist canonical qualification after binding the child, using the same intent and durable process receipt. Thread or turn creation requires both records and an identical current account, backend, and provider lineage decision. Supersession, partial evidence, corruption, or reconnect invalidates the authorization. Legacy direct-command checks remain available for ungoverned work. A governed direct command must satisfy the same canonical identity requirements before dispatch.

For Claude, a request event is completion evidence. It cannot authorize its own launch. Keep governed Claude ineligible until a separately specified and verified producer can bind the authenticated account and actual backend to stage, command, session, and current authority before task dispatch. The producer must define freshness and revocation, and the terminal event must use a launch-scoped authenticated channel and match that same session and candidate. A local port and matching JSON fields alone do not authenticate the sender. Synthetic receipt tests cannot satisfy this prerequisite or close #907. Reject replay, wrong launch token, stale and mismatched account or backend before treating the associated evidence as qualification. The observed CLI startup metric is a candidate for investigation. Its production of canonical identity with no task prompt on this installed CLI remains unverified.

## Authority and proposed exact implementation paths

Amend SM-CAV-007 lines 76 and 92 only for the named Codex app-server handshake described here. An unqualified task turn remains prohibited. Extend the existing implementation and scope boundary in the parent specification at lines 199 and 207 and follow its amendment rule at line 233. This authority amendment requires a separate spec-only, independently reviewed and CI-green PR merged before production implementation. Confirm the implementation manifest of exact paths in the governed issue on the merged authority revision before editing.

- `src/stagemesh/providers.py` and `src/stagemesh/execution.py` for the shared implementation and review launch boundaries.
- New `src/stagemesh/provider_codex_app_server.py` for the stdio handshake and exact thread/turn protocol. New `src/stagemesh/provider_identity_receipts.py` for producer-owned evidence validation and private identity binding.
- `src/stagemesh/provider_acceptance.py`, `src/stagemesh/provider_review_operations.py`, and `src/stagemesh/review_identity.py` for the current qualification and reviewer-lineage checks.
- `src/stagemesh/provider_operations.py` and `src/stagemesh/provider_pool.py` only if the approved handshake lifecycle requires a change to existing reservation or eligibility. No change to legacy launch behavior or role fallback rules.
- New `tests/test_provider_codex_app_server.py` and existing `tests/test_provider_acceptance.py`, `tests/test_provider_operation_dispatch.py`, `tests/test_review_operation_dispatch.py`, and `tests/test_distinct_review_roles.py` for synthetic regression and composed verification.

## Acceptance

1. Simulate distinct actors and providers with valid role-specific commands. Bind the resulting private identity references to the operation and successfully complete a composed implementation and review path.
2. Reject absent, invalid, wrong-session, wrong-stage, conflicting, stale, and swapped identities. Reject a same actor, account, publisher, or provider alias found in any contributing implementation origin, including prior repairs. Keep fallback qualification independent.
3. Demonstrate no task turn or tools before identity authorization. Test interruption before launch, after launch before process binding, after binding before canonical qualification, after qualification before the turn, and after the turn before terminal receipt. Prove cleanup, restart fencing, and the retained attempt limit at each boundary.
4. Keep raw provider IDs, credentials, and telemetry bodies out of reports and public artifacts. A missing Claude pre-dispatch binding or a mismatched terminal event is a refusal, as is missing or changed Codex account identity.
5. Preserve operator and specialist holds. Run synthetic tests, independent exact-head review, and Linux and Windows CI before closure. Collect production-like live evidence only under separate explicit scope.
