# Versioning and stable installs

StageMesh uses annotated Git tags, published GitHub releases, and immutable PyPI
files as reinstallable package points. Version 0.6.53 adds governed planning recovery,
shorter run-window output, and opt-in hosted merging for approved-spec projects. See the
[0.6.53 release notes](releases/0.6.53.md),
[0.6.52 release notes](releases/0.6.52.md),
[0.6.51 release notes](releases/0.6.51.md),
[0.6.50 release notes](releases/0.6.50.md),
[0.6.49 release notes](releases/0.6.49.md),
[0.6.48 release notes](releases/0.6.48.md),
[0.6.47 release notes](releases/0.6.47.md),
[0.6.46 release notes](releases/0.6.46.md),
[0.6.45 release notes](releases/0.6.45.md),
[0.6.44 release notes](releases/0.6.44.md),
[0.6.43 release notes](releases/0.6.43.md),
[0.6.42 release notes](releases/0.6.42.md),
[0.6.33 release notes](releases/0.6.33.md),
[0.6.32 release notes](releases/0.6.32.md),
[0.6.31 release notes](releases/0.6.31.md),
[0.6.30 release notes](releases/0.6.30.md),
[0.6.29 release notes](releases/0.6.29.md),
[0.6.28 release notes](releases/0.6.28.md),
[0.6.27 release notes](releases/0.6.27.md),
[0.6.26 release notes](releases/0.6.26.md),
[0.6.25 release notes](releases/0.6.25.md),
[0.6.24 release notes](releases/0.6.24.md),
[0.6.23 release notes](releases/0.6.23.md),
[0.6.22 release notes](releases/0.6.22.md),
[0.6.21 release notes](releases/0.6.21.md),
[0.6.20 release notes](releases/0.6.20.md),
[0.6.19 release notes](releases/0.6.19.md),
[0.6.18 release notes](releases/0.6.18.md),
[0.6.17 release notes](releases/0.6.17.md),
[0.6.16 release notes](releases/0.6.16.md),
[0.6.15 release notes](releases/0.6.15.md),
[0.6.14 release notes](releases/0.6.14.md),
[0.6.13 release notes](releases/0.6.13.md),
[0.6.12 release notes](releases/0.6.12.md),
[0.6.11 release notes](releases/0.6.11.md),
[0.6.10 release notes](releases/0.6.10.md),
[0.6.9 release notes](releases/0.6.9.md),
[0.6.8 release notes](releases/0.6.8.md),
[0.6.7 release notes](releases/0.6.7.md),
[0.6.6 release notes](releases/0.6.6.md),
[0.6.5 release notes](releases/0.6.5.md),
[0.6.4 release notes](releases/0.6.4.md),
[0.6.3 release notes](releases/0.6.3.md),
[0.6.2 release notes](releases/0.6.2.md),
[0.6.1 release notes](releases/0.6.1.md),
[0.6.0 release notes](releases/0.6.0.md), and [PyPI publishing](pypi-publishing.md).

A version bump or an unpublished draft does not establish a published release.
After the `v0.6.53` trusted-publishing workflow succeeds, install the exact public
version in a fresh environment:

```powershell
python -m pip install --no-cache-dir stagemesh==0.6.53
```

The preceding `0.6.52` release remains available for rollback. The older
0.5.0 GitHub release can still be installed by pinning its annotated tag:

```powershell
python -m pip install "stagemesh @ git+https://github.com/saketvishal/stagemesh.git@v0.5.0"
```

Current lines:

- `0.6.53`: governed planning recovery, compact run-window output, and opt-in hosted merging for approved-spec projects.
- `0.6.52`: live PR window baseline refresh, same-run orphan recovery, and exact planning-role preflight.
- `0.6.51`: verified external-merge reconciliation and automatic GitHub source completion for StageMesh-published PRs.
- `0.6.50`: role-aware review history, durable browser/review progress milestones, and automatic repair of the 0.6.49 false review step-cap block.
- `0.6.49`: one-time, same-origin headless evidence expansion for retained browser-review candidates, followed by receipt-bound independent re-review.
- `0.6.48`: one-time migration for exhausted legacy recovery budgets when newer verified browser evidence authorizes exact-candidate re-review.
- `0.6.47`: verified browser evidence recorded after persisted evidence findings authorizes one receipt-bound re-review by the originating reviewer.
- `0.6.46`: verified browser captures continue through hash-bound independent review without a redundant operator approval.
- `0.6.45`: safe automatic replay of invalidated exact-candidate browser capture recipes.
- `0.6.44`: measured CSS viewport evidence, fail-closed captures, and legacy false-FAIL retirement.
- `0.6.43`: exact visual-failure findings reach remediation providers, including recovery of 0.6.42 state.
- `0.6.42`: accountable exact-candidate headless browser evidence and visual-failure remediation.
- `0.6.33`: durable review-to-remediation progress and source-safe block preservation.
- `0.6.32`: bounded automatic Codex approval for unattended read-only review inspection.
- `0.6.31`: zero-configuration isolated dependencies and preserved-candidate recovery for missing validation tools.
- `0.6.30`: bounded two-round planning convergence and persisted one-revision upgrade recovery.
- `0.6.29`: shared bounded planning-role correction, including challenger finding schemas.
- `0.6.28`: bounded planner protocol correction and exact existing-file specification references.
- `0.6.27`: executable current-candidate development qualification, unified release gates, and bounded planner revision.
- `0.6.26`: audited pre-cutover challenge migration, interruption reconciliation, and reroll prevention.
- `0.6.25`: contract-aware challenge context, correct planning/approval ordering, and actionable decision reporting.
- `0.6.24`: exact aggregate planning budgets, atomic artifacts, and safe automatic label continuation.
- `0.6.23`: unambiguous wrapped planning JSON and internal acceptance-task isolation.
- `0.6.22`: visibly bound overlong provider finding summaries without discarding executed planning.
- `0.6.21`: retain governing-spec holds until exact merged-pin proof succeeds.
- `0.6.20`: compact plan exclusions and fail-closed completed-spec dependency reconciliation.
- `0.6.19`: compact scope output, exact headless Agy permissions, and no duplicate post-merge CI.
- `0.6.18`: compact, rate-limited run-window capacity progress.
- `0.6.17`: safe automatic Agy setup and read-only bundled-skill access.
- `0.6.16`: governed SDD initialization, truthful readiness, and Unicode-safe Windows output.
- `0.6.15`: Markdown no-edit admission, fail-closed Grok tools, and terminal review parsing.
- `0.6.14`: contract-aware task admission, truthful AGY readiness, and clean interruption.
- `0.6.13`: zero-call init migration of exact unsafe built-in provider defaults.
- `0.6.12`: invocation-time unattended provider tool and desktop isolation.
- `0.6.11`: provider-home capability isolation for unattended Grok workers.
- `0.6.10`: headless provider isolation from inherited desktop and browser session bridges.
- `0.6.9`: provider-plugin discovery and activation reconciliation; StageMesh blocked-label cleanup.
- `0.6.8`: run-window materializes deterministic contracts before conflict-aware scheduling.
- `0.6.7`: existing-project GitHub admission migration and truthful init readiness.
- `0.6.6`: zero-friction authenticated GitHub issue classification during init.
- `0.6.5`: actionable GitHub task-admission reasons in run-window reports.
- `0.6.4`: safe rerun migration from StageMesh's exact generated placeholder to a detected real gate.
- `0.6.3`: guided test-command setup and explicit coding-agent authorization during init.
- `0.6.2`: authoritative init/run-window repository and provider preflight agreement.
- `0.6.1`: truthful init readiness, concise CLI discovery and Windows deep-path packaging.
- `0.6.0`: first PyPI release line and zero-config GitHub intake; retained rollback release.
- `0.5.0`: release line for operator visibility, scoped selection and reliability.
- `v0.4.0`: previous published release and retained rollback package.
- `v0.3.0`: focused-reading and relevant-test defaults.
- `v0.2.2` and `v0.2.1`: historical rollback releases.
- `v0.1.0`: historical fallback at the post-task-266 baseline.

Release rule:

1. Align `pyproject.toml`, `src/stagemesh/__init__.py` and `build_backend.py`.
2. Independently review the exact candidate and pass required Windows/Linux and
   attribution checks before normal integration into protected `main`.
3. Verify the actual merged source, build assets from its clean checkout and
   record source provenance and checksums. Cut and push an annotated tag from
   that proven `main`, then publish the GitHub release with those assets.
4. Before starting new development, bump `main` to the next `.dev0` version.
5. Update a project-local runtime only with separate authorization while its
   owning processes, windows, executions and claims are idle. Publishing a
   release does not update installations, activate schedules or clear uncertain
   process ownership. Keep the previous verified wheel for rollback; inspect
   persisted-state compatibility before downgrading and preserve state backups.

Before replacing a development runtime, record its `stagemesh --version` build
commit and inventory any supported project settings or behavior carried by local
patches. Carry those patches into reviewed StageMesh source before qualifying a
successor. Run `python scripts/development_journey_acceptance.py` on the exact
replacement revision. It installs that wheel, checks both planning approval
modes and drives the operator approval workflow. The governed planning CI suite
checks approved-spec authorization, independent challenge, and PR publication.
Treat a compatibility failure as a release blocker unless the owner approves
the behavior change and its migration.

The unpublished dev6 runtime inferred `approved-spec` for some governed GitHub
projects when the key was omitted. The published default is `operator`. For
those development installations, verify the effective approval mode on both
builds and have the project owner explicitly select the intended mode before
switching. `stagemesh config --json` reports the effective mode on the candidate.

## Version 0.3.0: focused defaults in every repository

All implementation and review providers receive focused-reading and proportional
testing guidance without per-client setup. Conventional nearby Python and
Vitest/Jest checks are discovered using bounded path probes; validation reads the
exact candidate tree. Declared gates and invariants are always executed and
recorded, even when the advisory planner prefers a narrower check. Unknown
frameworks retain declared validation rather than guessing an unsafe command.
See `docs/focused-validation.md` for selection limits and package boundaries.

Clients receive this behavior only after installing the published 0.3.0 wheel or
annotated tag. Never overwrite a released 0.2.2 wheel or replace a live runtime.
Keep the published 0.2.2 package for rollback. No client configuration or existing
contract is rewritten by this release.

## Patch 0.2.2: execution ownership and failure handling

This patch contains the independently reviewed fixes in PR #364:

- Verify Windows provider ownership using the process handle already owned by
  StageMesh when querying the PID is unavailable. Unverified ownership still
  refuses termination and retains the claim for inspected recovery.
- Stop on established validation command-launch failures before spending coding
  attempts. Candidate import failures, missing data and test timeouts retain
  bounded remediation; no validation gate is skipped or weakened.
- Attribute progress and heartbeat lines to the actual execution actor, including
  fallback providers, and report terminal failure reasons.

Clients receive these changes only after installing **0.2.2** from its annotated
`v0.2.2` tag or the immutable wheel attached to that GitHub release. A local
untagged build or an unpublished release draft is not stable publication. Do not
replace an existing 0.2.1 package with different code under the same version.
Keep the published 0.2.1 wheel available for rollback, and wait for owning
StageMesh processes to exit before upgrading or rolling back a shared runtime.


## Patch 0.2.1: isolated gate dependencies

Version 0.2.1 was reviewed and integrated through PR #363. The annotated
`v0.2.1` tag and its GitHub release provide the stable wheel, source archive,
manifest and checksums. It remains available for client rollback after 0.2.2
is published. Do not describe an untagged local wheel as a
published stable release.

Every shipped fix must change the package version in `pyproject.toml`,
`src/stagemesh/__init__.py`, and `build_backend.py`. Use a patch version for
compatible fixes, a minor version for new compatible capabilities, and a major
version for incompatible public contracts. Package metadata, CLI runtime version,
and wheel version must agree. A client must install the released package to get
runtime fixes; never patch client-local installed source files or inject hooks.
An already running process does not reload a newly installed package. Install
only after StageMesh's owning processes have exited; do not terminate a client
run to upgrade it. A live provider's unresolved ownership is a separate safety
condition and is never cleared by upgrading.

### Candidate Python dependency environments

StageMesh automatically discovers conventional project-local `.venv` and
`node_modules` directories adjacent to tracked dependency manifests. Clients
may override that discovery with `.stagemesh/validation-environments.json`:

```json
{
  "schema_version": 1,
  "python": {
    ".venv": "apps/api/.venv",
    "apps/api/.venv": "apps/api/.venv"
  }
}
```

Each key is a private `.venv` path in the temporary candidate checkout; its
value is a preinstalled `.venv` in the operator repository. This example also
supports Windows gate scripts that resolve a relative interpreter from the
checkout root before setting a backend child working directory. Other clients
configure their own paths; StageMesh contains no Caventra paths or application
imports. Without this file, only conventional tracked-manifest environments are
discovered; untracked declarations never authorize dependency reuse.

Provisioning uses the source environment's own Python with site startup disabled,
including when StageMesh and the client use different Python minor versions.
The fresh environment references only the dependency directory with a plain path
entry; it does not execute the operator environment's editable-install `.pth`
files. Application source, tests, Git HEAD, and gate commands remain candidate-local.
Paths and symlink destinations must stay inside their respective repositories.
Existing candidate environments are never replaced. Tracked manifests and common
lockfiles must match, allowing Git line-ending normalization. A lockfile present
only as an untracked operator artifact is not a repository dependency declaration.
Dependency changes require an explicitly matching environment; no automatic
package installation, gate omission, result fabrication, or shared directory
junction is used. Candidate cleanup removes only its private environments.

Install a verified wheel through the existing standalone installer/package
workflow and verify `stagemesh runtime-info` reports the new version and source
commit. Retain the previous wheel for rollback. Publish the annotated stable tag
from reviewed main using the release rule above, then clients can pin that tag.
