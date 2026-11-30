# StageMesh stabilization plan — November 30, 2026

## Objective and acceptance

Stop using each new Caventra task as the place to discover another runner defect. Demonstrate reliable delivery across varied tasks, using one identifiable installed build and preserved evidence.

The founder's operational target is ten varied tasks, all completed, with at most one task requiring one or two interventions. Report interventions, automatic retries, elapsed time and unsuccessful provider attempts separately. This practical target does not replace the existing stricter ten-task zero-intervention autonomy certification. A code change during qualification starts a new candidate run; retain the earlier failures rather than silently restarting the count. A genuine approval or external dependency remains a correctly reported hold, and is not counted as a delivered task.

## Evidence established in this investigation

Inspected published main `926271350ce1b83715814b28436eaf8c85133b9a` and the cumulative draft `2a2604416e3055e06a7cb2c55893c819fd056ca6`. The readiness code examined is identical between them. The exact Windows installation used for the latest item-five attempt is not yet established.

1. **Confirmed readiness evidence gap.** In a disposable repository, strict provider selection reused a passing receipt after the provider's review command was replaced. The replacement command was callable but exited 19; selection still returned `eligible`. Receipts identify the provider and capability, but do not bind the command. This is a cross-task prerequisite defect; it is not yet proven to have caused the latest item-five incident.
2. **Intentional default that is insufficient as certification.** Normal provider selection admits never-tested providers. Strict mode is optional. Existing tests explicitly preserve this compatibility policy. A declared capability or callable CLI must not be presented as proof of a working unattended review session.
3. **Misleading evidence vocabulary.** `scripts/live_acceptance.py` labels a historical failed provider execution `PROVEN`, meaning an invocation happened. That does not establish successful review or end-to-end delivery. Its overall PASS is not a live-provider qualification certificate. Keep this reporting correction separate from admission behavior.
4. **Known incident class already has a repair.** Commit `2d75ba975ea24cf8d973631ae596a3b411f585ea` on November 19 changed Codex unattended command handling for read-only Git approval failures. The latest failure therefore needs command/build/environment evidence before another permissions patch is justified.
5. **Existing tests have a limited boundary.** Thirteen focused readiness and reviewer-hold tests passed during this audit, while the changed-command reproduction exposed the gap. The installed development journey uses scripted providers. It cannot establish actual provider permissions, authentication, semantic review, or Windows operation.
6. **Repeated integration failures are documented.** PRs 858–865 and 867–872 cover persistent evidence holds, retained reviews, baseline/source ordering, planning-role capability, literal scope, stale approvals and workflow repair. Several draft records explicitly leave live delivery unverified. One repaired task does not establish generalization to the next task.

## Work packages and order

| Package | Work | Completion evidence |
| --- | --- | --- |
| A. Incident reconstruction | Preserve failing task state and correlate task, candidate, runtime source SHA, actual provider command identity, stage, review role, first failure and recovery decisions. Distinguish new failures from repeats of a superseded incident. | A failure ledger with exact evidence and unknowns; no inferred resolution from later stage progress. |
| B. Readiness evidence | Bind passing live checks to each stage command and its resolved executable. Reject mismatched evidence and require fresh proof for strict mode when legacy receipts lack identity. Align selection and diagnostics. | Old behavior fails regression; changed implementation passes command-change, legacy, stage-isolation, fresh-check and restart cases. |
| C. Early operational qualification | On the actual host, prove candidate checkout, file access, read-only Git inspection, structured review, role independence, cleanup and authenticated source/delivery access before a long coding window. Preserve authorization and avoid granting broad permissions. | Receipts for the exact installed build, effective commands and host; actual inspection evidence, not a model's unsupported PASS. |
| D. Recovery/state composition | Replay saved planning, scope, review and interrupted-run failures through normal unfiltered selection. Keep valid candidates and evidence; revalidate only what changed. A transient infrastructure failure must not trigger unrelated implementation. | Saved-state regressions plus fault injection at handoff boundaries; bounded recovery with actionable terminal reasons. |
| E. Varied-task qualification | Run the matrix below on a fixed candidate. Include unseen tasks withheld from repair development. Run deterministic transport/provider faults separately from real-provider qualification. | Ten delivered tasks meeting the founder target; exact candidate test/review/PR evidence; all failed attempts retained. |
| F. Release and installation | Independent review, exact-commit Linux and Windows CI, installed-wheel replay and source provenance. Apply the accepted build to the owner's runner only when idle. | Reviewed PR and installable artifact; Windows task-doctor confirms preserved work and current blockers before resumption. |

## Varied-task matrix

Use disposable repositories and synthetic data. Do not modify Caventra product files or its live ledger for qualification.

| Task | Distinct risk exercised |
| --- | --- |
| 1 | TypeScript contract change with a literal file manifest and named tests |
| 2 | Python API behavior with a module-specific validation command |
| 3 | UI behavior with explicit, exact-candidate browser evidence |
| 4 | Existing workflow edit explicitly authorized in the task contract |
| 5 | Multi-package integration with a dependency that must finish first |
| 6 | New evidence requiring plan revision within unchanged authorized scope |
| 7 | Review-provider outage, alternate independent reviewer and retained candidate |
| 8 | Process interruption and restart after validation, without repeating implementation |
| 9 | Source refresh failure and later recovery without acting on stale authority |
| 10 | Unseen task plus an unrelated genuine owner-decision hold; eligible work must proceed |

Vary provider assignments and task order. Execute fresh-state and persisted-state variants. Compare preview, admission, dispatch, resume and promotion decisions. Include negative controls for changed scope, withdrawn authority, stale review, same implementer/reviewer and failed tests; correct refusal is required, not a failure to suppress.

## First repair scope

Authorized by the founder's request to create the plan, perform deep analysis and begin StageMesh fixes. This is a draft repair, not permission to merge, release, upgrade the owner's installation, weaken gates or change Caventra.

Literal editable paths for package B:

- `src/stagemesh/provider_acceptance.py`
- `src/stagemesh/provider_pool.py`
- `src/stagemesh/readiness.py`
- `src/stagemesh/cli.py`
- `src/stagemesh/test_taxonomy.py`
- `tests/test_provider_acceptance.py`
- `tests/test_provider_pool.py`
- `tests/test_quota_live_retry.py`
- `tests/test_readiness.py`
- `docs/provider-readiness.md`
- `docs/stabilization-2026-11-30.md`

The first repair binds configured stage argv and resolved executable location. It does not attest changes to a binary or settings file in place, host security policy, remote credentials, or live model behavior. Those remain explicit package-C work rather than a claim that one hash fixes every readiness failure. Do not change normal optional-live policy silently. A known command mismatch is a distinct refusal; legacy unbound receipts are unproven under strict selection.

## Validation and release boundaries

Start with a failing reproduction on published main. Then test unchanged-command acceptance; command/argument/case/executable changes; stage-specific isolation; legacy receipts; failed checks; refresh; persisted restart; and CLI/doctor consistency. Broaden to provider pool, quota recovery, readiness and run-window tests because they share this decision. Run repository quality and attribution. Installed-wheel evidence must use the committed candidate, not an editable source import.

No independent review, Windows owner-host replay, real-provider ten-task run or exact latest item-five root cause is claimed by this plan. The local saved output covers an earlier 112-minute window ending at candidate `af96c5e571`; the latest GitHub blocker names candidate `2181953095`. They must not be conflated.

## Recovered continuation checkpoint

The earlier working tree and plan were recovered on November 30 and copied into an isolated continuation based on `926271350ce1b83715814b28436eaf8c85133b9a`. The original repair checkout was preserved. Package B now binds stage receipts to command identity, refuses known command mismatches, and checks both served stages in strict doctor readiness. A passing implementation check can no longer hide changed review configuration.

An executable regression on the unchanged base accepted an old PASS after the reviewer was replaced by a callable command exiting 19; the repaired candidate refuses it. Five new regressions cover replacement and refreshed results across database reopen, stage isolation, legacy receipts, arguments and executable identity, configuration changing during the check, and strict doctor stage aggregation. The affected provider acceptance, provider pool, readiness and quota retry suites passed **147 tests** in 12.60 seconds. Synthetic provider subprocesses were used; no paid provider calls or Caventra files were involved.

Initial validation found older test fixtures lacking command identity and a host-level tool Git identity; fixtures were updated to represent bound receipts and test subprocesses were isolated from the host Git identity. This is focused readiness evidence, not completion of packages A/C/D/E/F or the ten-task live delivery target.
