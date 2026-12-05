# SpecFlow authoring and delivery handoff

**Draft for review.** Governing objective [#420](https://github.com/saketvishal/stagemesh/issues/420). This is the proposed first engineering slice of idea-to-PR delivery.

## Outcome

A maintainer gives StageMesh one bounded software objective in an existing repository. StageMesh turns it into a reviewed, repository-native specification, presents any consequential decisions for approval, and uses the approved scope to prepare and deliver the implementation through its existing task workflow. The maintainer supplies the objective and the decisions their repository policy reserves for them.

The first proof runs on a fresh feature in a disposable repository under normal repository permissions. It uses an existing codebase, one cross-module dependency, a material ambiguity, and ordinary validation. An approved backlog issue can use the current implementation path directly.

## Requirements

| ID | Required behavior |
| --- | --- |
| SF-01 | Take the objective and its source, the repo baseline, and the applicable repository policy as inputs. Read current behavior, specs, and decisions first. Cite the evidence that resolves assumptions. Ask the responsible decision-maker only when an unresolved choice materially affects scope, correctness, privacy, or acceptance. |
| SF-02 | For an objective with several independently testable capabilities, identify their boundaries and dependency order. Draft the observable behavior, interfaces, ownership, relevant failure and recovery behavior, and acceptance checks. Use the repository's established artifact format and put unresolved decisions where they affect the spec. |
| SF-03 | Run an independent planning challenge and record its actionable findings against the exact draft. Reconcile findings in a versioned revision. The recorded approval applies to the reviewed spec revision and scope. Changes to the approved behavior or scope require a new approval. |
| SF-04 | Keep specification authoring scoped to planning artifacts. Prepare a reviewable spec change with the original objective, exact proposed implementation scope, and verification steps. Use the repo's existing approval authority and StageMesh's recorded planning approval. Implementation starts after the current scope, approval, and dependencies satisfy the existing admission checks. |
| SF-05 | Hand approved slices to the ordinary StageMesh task lifecycle. Each slice carries its allowed paths, dependency, spec pin, and acceptance checks. Validation and independent implementation review bind to the exact candidate delivered for approval. Report which original acceptance scenarios have passing evidence and which remain open. |
| SF-06 | Persist authoring, challenge, approval, and delivery state through interruption. On restart, reconcile on current authority and the existing draft or candidate. If evidence is stale or an authorized decision is missing, expose the blocked stage and the smallest actionable reason. |

## Architecture and scope

- Use [objective governance](../objective-governance.md) for the original objective, dependency graph, challenge lineage, and outcome evidence. Use the [existing planning and delivery workflow](../reliable-delivery.md) for task approval, scoped execution, review, and PR delivery.
- Use repository configuration to select the specification format, authorized roles, checks, and publication policy. The initial proof uses a Markdown spec and the disposable repo's existing tests. The product interface should let a repository with an existing spec convention keep it through its own configuration.
- Use the ordinary StageMesh run-window workflow for progression after objective intake. Route pending specification review and approvals through its existing operator and evidence surfaces. Record the spec revision, task contract, candidate SHA, and validation and review results together in the run evidence.
- First-version product scope is one bounded objective, one governing spec, and the admitted dependent slices through a reviewed PR. Repository policy governs merge. Implementation scope and exact validation commands are frozen in the approved implementation plan derived from this spec.

## Acceptance scenarios

| Case | Evidence required |
| --- | --- |
| SF-A01 | A maintainer supplies an idea with a decision already recorded in the repo and a separate material ambiguity. The draft cites the recorded decision, asks only about the ambiguity, and preserves the answer in the affected requirement. |
| SF-A02 | Two capabilities share an interface. The reviewed spec assigns ownership, orders the dependency, and identifies observable verification for each slice. The draft writes only to its planning scope. |
| SF-A03 | An independent challenger finds a planted omission. StageMesh records the finding and the amended revision. Old review or approval evidence cannot authorize the revised scope, and implementation remains held until approval is recorded. |
| SF-A04 | After approval, the same workflow admits the first eligible slice with its approved paths and acceptance check. The dependent slice waits until its prerequisite is accepted. The delivered PR's candidate matches validation and independent review evidence. |
| SF-A05 | Interrupt and restart after saving a draft, and again after assigning a publication identity. The same draft or PR is recovered once. Evidence from another revision does not qualify the current candidate. |
| SF-A06 | Run one approved issue through the ordinary task path as a compatibility control. Then run the fresh-objective scenario in a second disposable repository with a different spec layout and test command. Record any repository-specific setup and operational intervention. |

## StageMesh's own development record

Use this draft as the specification review for the first SpecFlow change in StageMesh. Record approval on the exact revision before implementation. The implementation PR should link that revision, its scoped plan, and results for the relevant acceptance cases. Review the delivered behavior against the original objective. Use focused local tests for the changed path and the repository's existing required CI. Capture the installed runner version, actual role identities, candidate and checks, and interruptions for the disposable end-to-end trial.

The existing installed development journey is the scripted control for approved-task execution. The [#420 qualification sequence](https://github.com/saketvishal/stagemesh/issues/420) governs when the fresh-objective pilot proceeds. Record that pilot and the broader [Founder Hands-Off qualification](../founder-hands-off.md) separately.
