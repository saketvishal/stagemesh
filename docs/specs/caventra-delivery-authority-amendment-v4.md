# Provider-neutral qualification for SM-CAV-007

Specification version `caventra-delivery-authority-amendment/4`

This amendment supersedes [amendment 3](caventra-delivery-authority-amendment-v3.md) for the implementation and acceptance of [issue #907](https://github.com/saketvishal/stagemesh/issues/907). The Codex and Claude handshake drafts remain historical. [The delivery objective](caventra-delivery-recovery-objective-v1.md) and [amendment 2](caventra-delivery-authority-amendment-v2.md) continue to govern the other task, review, and recovery requirements.

## Provider selection and dispatch

Use the existing provider registry, authorized stage commands, and provider pool. A project may configure one implementation provider or an ordered pool of eligible providers. With an already-approved task, a single eligible implementation provider suffices for implementation. Provider selection respects the project's planning, review, scope, and approval policies.

For IMPLEMENT and REVIEW, use the existing stage-command qualification and record the selected provider, stage, resolved command identity, current readiness, and dispatch lineage. A missing, stale, cancelled, failed, or mismatched check cannot authorize dispatch. Known aliases and configured identity collisions cannot satisfy required independent review. Record the strength of the identity evidence accurately. Command readiness never attests to a provider account, session, billing route, or permission that StageMesh did not verify.

Preserve exact candidate validation and required independent review under the current project policy. When no eligible independent reviewer is available, retain the candidate and its passing validation with a clear pending-review reason. A provider's self-review cannot satisfy independent review. A configured human reviewer may supply independent evidence through an existing authorized mechanism that binds the review to the exact candidate. Advance PR delivery or promotion only as the existing project's policy permits. Keep specialist and owner holds in force.

## Provider-specific options

Provider-account attestation, Codex app-server startup, and Claude SDK startup with exact-turn telemetry are optional provider capabilities outside #907 delivery. Using the existing authorized commands does not depend on an MXC backend, a new Windows user or sandbox setup, a dedicated provider home, or a pinned Claude SDK. Preserve configured permissions and containment. An unsupported or unqualified special transport remains ineligible if a project explicitly selects it.

Keep the existing durable attempt ownership, confirmed cleanup, unknown-outcome fence, and replacement limit. Preserve protocol-neutral fixes for a reproduced defect in a narrowly scoped runtime change. The provider startup work in [draft #966](https://github.com/saketvishal/stagemesh/pull/966) is outside this acceptance path. Existing commands and provider configuration remain the normal entry points.

## Acceptance

1. From a clean installed candidate, run an already-approved bounded task in a disposable repository using the ordinary StageMesh CLI and one configured implementation provider. Verify authorized dispatch, exact scope, the validated candidate SHA, and provider and stage records. Exercise PR delivery through the existing fixture or authorized disposable remote. Use an eligible independent reviewer when required by the policy under test.
2. Show that a second provider can be selected using the same existing interface, and that a configured pool can select another eligible provider within the existing attempt budget. Scripted plugins or commands may prove adapter behavior. Report installed live-provider behavior separately.
3. Show refusal for a missing, stale, or changed stage command, an unauthorized provider, a same-identity reviewer where independence is required, and an unresolved prior start. Show that a missing independent reviewer preserves the exact candidate and validation.
4. Record the tested commit, commands, outcome, independent review, and applicable Linux and Windows checks. An installed synthetic canary may satisfy #907's provider-neutral acceptance. It carries no credit toward the separate live release or Caventra qualification tracked by [#811](https://github.com/saketvishal/stagemesh/issues/811). Additional production work requires a reproduced failure against this scope.

Runtime changes follow this specification after it is merged. Name the exact affected files on #907 or the issue that owns a reproduced cross-cutting defect before publishing a runtime change. Keep that change separate from this amendment.
