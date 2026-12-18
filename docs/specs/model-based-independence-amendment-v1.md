# Model-Based Independence and Provider-Independent Routing Amendment

Specification version `model-based-independence-amendment/1`

This amendment governs provider-independent and model-independent execution across StageMesh's governed development lifecycle. It extends [Amendment v4](caventra-delivery-authority-amendment-v4.md) and [Amendment v5](caventra-delivery-authority-amendment-v5.md) without weakening any planning, specification approval, authorization, security, scope, validation, independent review, or delivery gate.

## Routing Priority for Independent Roles

For every AI-powered lifecycle role requiring independence — including Planning and Independent Plan Challenge, Implementation and Independent Implementation Review, Remediation and subsequent review, and Normal vs Adverse Review — StageMesh MUST evaluate eligible routes using existing configuration, authorization, capability, health, and capacity mechanisms in strict priority order:

1. **Priority 1 — Independent Qualified Providers:** Prefer distinct qualified providers whenever an eligible cross-provider combination exists.
2. **Priority 2 — Distinct Verified Models Within One Provider:** When no eligible independent provider combination exists, and ONLY when explicitly authorized by the project policy (`routing.allow_same_provider_model_independence: true` for implementation/review; `planning_gate.allow_same_provider_model_independence: true` for planning/challenge), select a distinct, verified effective model within the same authorized provider.
3. **Priority 3 — Governed Capacity-Wait or Blocked State:** When neither Priority 1 nor Priority 2 is possible, preserve the task, candidate, receipts, specification bindings, and recovery state, and enter the existing governed capacity-wait (`WAITING_FOR_CAPACITY`) or blocked state. Never weaken independence requirements to proceed.

Deterministic validation, Git operations, and integration remain deterministic and must never be converted into AI tasks.

## Model Identity, Discovery, and Failure Boundaries

StageMesh MUST distinguish and preserve:

- **Configured model:** Model ID pinned in project configuration or role model list.
- **Authorized model:** Model ID explicitly allowed for the provider in project policy.
- **Available model:** Model ID discovered through a provider-supported read-only mechanism or verified through live qualification; never assumed from public documentation.
- **Requested model:** Exact model ID passed to the provider CLI for a specific execution.
- **Verified effective model:** Exact model ID attested by the provider's execution output/telemetry receipt.
- **Model-specific failure (`model_unavailable`):** Failure of one model ID (e.g., unknown/unsupported/entitlement-denied model) that cools down only `(provider, model)` while leaving other approved models on that provider eligible.
- **Provider/account-wide failure (`quota_rate_limit`, `authentication_failure`, `provider_permission_denied`, `provider_unavailable`):** Failure of the shared provider account or billing pool that cools down the entire provider across all models so StageMesh never retries other models sharing the same unavailable account.

## Same-Provider Model Independence Rules

Different command arguments, flags, or model aliases alone NEVER establish same-provider independence. Same-provider independence requires ALL of:

1. Explicit project policy authorization (`allow_same_provider_model_independence: true`).
2. Independent executions for each role.
3. Non-empty **verified effective model** evidence on both roles.
4. Canonically distinct requested and verified effective models, with no alias collision (including configured `model_aliases` and canonical normalization).
5. Durable model-bound receipts recording `requested_model`, `verified_effective_model`, and `independence_basis`.

Missing or unverified effective-model evidence MUST cause refusal (`effective_model_unverified`). Alias collisions MUST cause refusal (`not_independent` / `model_alias_collision`).

## Backwards Compatibility and Historical Receipts

- Existing project configurations without model routing or `allow_same_provider_model_independence` preserve their existing supported behavior.
- Historical receipts and legacy planning/review records are never silently reinterpreted or mutated.
