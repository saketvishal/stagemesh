# run-window

`stagemesh run-window` executes an unattended, bounded work window in PR mode. It wraps the survivor-wave execution engine in automatic task selection and strict safety checks designed for hands-off operation.

## Purpose

`stagemesh run-window` provides an unattended bounded work window in PR mode:
- **Automatic task selection:** Automatically selects runnable tasks (`OPEN`, not `DONE`, eligible under the scheduler, not parked, not blocked, not waiting on dependencies or an objective root, with no active claim or running execution).
- **Time-bounded operation:** When the time budget expires, executing stages finish, while queued tasks and later stages remain resumable. No new stage starts after the deadline.
- **Safe PR integration:** Integrates finished work onto `wave/staging` and opens pull requests against `main` for completed tasks without moving local `main`.
- **Never merges:** The command never merges PRs. Merging remains an explicit operator action.

## Quick start

    stagemesh run-window

This is the whole command. It runs in PR mode for 45 minutes with concurrency 2 and 8 steps per task, never merges, does not clean
up worktrees, closes no issues (only a PR merge does), and writes a report to `.stagemesh/reports/run-window/<timestamp>.json`
(the directory is created for you). Preflight and stop rules are unchanged. Flags override only themselves, so
`stagemesh run-window --concurrency 3` changes only the concurrency.

The terminal summary shows attempted tasks, warnings, failures, pull requests, the report path,
and the next action. Use `--verbose` to include all preflight checks and task exclusions in the
terminal. The JSON report retains the full diagnostics, and `--json` prints them to stdout.
Use `--no-progress` to silence live events on stderr.

## Options

| Option | Default | Description |
| --- | --- | --- |
| `--duration` | `45m` | Time budget, e.g. `2h`, `90m`, `45s` or `1.5h`. Running stages finish; no new stage starts after it. |
| `--concurrency` | `2` | Coding-process capacity to keep occupied while independent coding work is ready. |
| `--verification-concurrency` | `2` | Separate bounded process capacity for planning, validation, review and integration. |
| `--max-steps-per-task` | `8` | Step budget for each task. Tasks reaching this cap remain `OPEN` and marked `resumable`. |
| `--max-tasks` | `10` | Maximum number of tasks to attempt during the window. |
| `--tasks` | All eligible | Comma-separated task IDs (e.g. `155,156`) to restrict the window to specific tasks instead of automatic selection. |
| `--integration pr\|local` | `pr` | Integration mode: `pr` (default) lands work on `wave/staging`, opens PRs, and leaves local `main` untouched; `local` lands work directly on the integration branch (moving local `main`) without opening PRs. |
| `--no-pr` | Off | In PR mode, do not open PRs for tasks reaching `DONE` (work remains on the staging branch). |
| `--ci-mode batch\|immediate` | `immediate` | CI publishing strategy: `immediate` (default) publishes each completed task PR individually; `batch` combines compatible tasks into an integration batch and publishes only the terminal combined candidate to avoid redundant hosted CI runs. |
| `--strict-live` | Off | Require fresh passing live acceptance results in preflight and in every child runner, for both implementation and review. Default windows still exclude providers with recorded live-check failures. |
| `--allow-stale-runtime` | Off | Development bypass: allow starting even if the installed CLI runtime lacks commands present in source. |
| `--plan` | Off | Read-only mode: run preflight checks and show which tasks would be picked or left alone without starting any work or recovering executions. |
| `--verbose` | Off | Show detailed terminal output for a run or a plan, including successful preflight checks and all task exclusions. |
| `--follow-up` | Off | Explicitly authorize ONE scheduled follow-up per delivery the window leaves pending (publication deferred, or a published PR waiting for hosted checks). It may publish unless `--no-pr`, and merge only when automatic merging was requested in this same command; it ends itself when delivered, blocked or expired, and removes its schedule. See `docs/reliable-delivery.md`. |
| `--follow-up-interval` | `10m` | How often a scheduled follow-up wakes. |
| `--follow-up-ttl` | `24h` | How long a follow-up may keep trying before it ends with one actionable blocker. |
| `--report` | Auto-generated for execution | JSON report path. A plan refused for missing GitHub setup writes a report only when this path is specified. |

## Live Progress

### Continuous coding capacity

`--concurrency 5` gives coding its own five-process capacity. Planning,
validation, review and integration use the separate verification capacity
(default two), so a task moving to validation releases its coding slot.
The existing worker engine dispatches one bounded lifecycle step per child
process, retaining the task's total step budget, isolated worktree and evidence.
It refills free coding slots and reconsiders newly ready dependencies after
each completion, without waiting for an unrelated slow task or a fixed batch.

The live stream and JSON report show coding/verification occupancy and coding
idle reasons. A source shortage or a scope/exclusive-resource conflict is
reported rather than bypassed. Protected paths, named resources, claims,
provider eligibility, stop controls and exact-candidate validation/review
remain enforced. Ownership persists across stage yields. Main landing still
waits for workers to quiesce and uses the existing serialized integration path.
The dispatcher starts no new lifecycle step after the window deadline. In
automatic-merge mode, a downstream task waits for its prerequisite to land
remotely; unrelated ready tasks can continue developing in parallel.

Background source discovery, including resumed window children, adds newly declared dependencies while preserving registered
prerequisites in the durable ledger. An omitted declaration cannot silently release a dependent after a window restart.
Removing an obsolete prerequisite remains an explicit source reconciliation action, such as `stagemesh queue-reconcile --write`;
the default source-sync API retains that reconciliation behavior.

For five coding processes and two verification processes:

```powershell
stagemesh run-window --duration 2h --concurrency 5 --verification-concurrency 2 --max-tasks 100 --merge-policy stagemesh
```

These are process limits, so this example can run seven child processes at
once. Five coders can be sustained only while five independent coding tasks
and their required providers are available. Validation work does not count
as a coder. A failed task releases its process slot while its evidence and
resumable candidate are preserved.

While the window runs, one line per event is written to stderr and flushed immediately, for example:

```
[2m05s] task 238: started (up to 8 steps)
[2m07s] task 238: implementation provider grok (order: grok > claude)
[2m07s] task 238: implementation started
[3m09s] task 238: implementation still running (provider grok), 1m02s so far
[5m41s] task 238: candidate 3f9a1c0b2e created by grok
[5m58s] task 238: validation passed on 3f9a1c0b2e
[7m20s] task 238: review passed on 3f9a1c0b2e
[7m31s] task 238: opening PR
```

Lines come from the ledger the task's child process writes (executions, candidates, evidence, provider events); the progress reader never calls a provider and never writes. The report on stdout, human or `--json`, is unchanged. `--heartbeat SECONDS` sets how long a running step may be silent before a heartbeat line (default 60, `0` = off); `--no-progress` turns the stream off.

## Preflight Checks

Before any work begins, `stagemesh run-window` runs preflight checks and refuses to start (exit code `2`) if any required condition fails:

- **Stale installed runtime:** The installed CLI runtime is missing commands found in source (unless permitted with `--allow-stale-runtime`).
- **Damaged ledger:** The SQLite ledger fails database integrity checks (`PRAGMA quick_check`).
- **Paused queue:** Queue admission is not running (e.g. paused via queue controls).
- **Live or unknown-identity executions:** Active executions exist whose process is `LIVE` (operator must wait or terminate) or `UNKNOWN` (fails closed; requires operator verification via `stagemesh recover-stale`). Executions provably `DEAD` are recovered automatically.
- **Active claims:** Active claims exist without running executions.
- **Integration branch freshness:** A PR-only window fetches the integration branch before synchronizing the task source. It fast-forwards a clean, idle checkout to the verified remote commit. It stops on unavailable Git access, an unsafe checkout update, or a branch with local-only commits. A read-only preview queries the remote and reports a mismatch without moving the checkout.
- **Providers that cannot implement and independently review:** The configured provider setup cannot supply both implementation and independent review capabilities, or fails live acceptance when `--strict-live` is active.
- **Unwritable report path:** The report file cannot be written to the designated `--report` location.

In PR mode, preflight also verifies that the project checkout is on the integration branch (`main`) and that `wave/staging` has not diverged from `main`.

## Stop Rules

While running, the window monitors safety invariants and stops immediately (exit code `1`) if any of these occur:

- **New orphan-recovery events:** A new orphan event is recorded in the ledger during the window.
- **The same infrastructure failure on two tasks:** Two tasks experience the same shared infrastructure failure.
- **Local main moving in PR mode:** Local `main` moves or advances while executing in PR mode.
- **An execution or claim left after a runner exited:** A runner terminates but leaves an active execution or claim behind (process cleanup failure).

## Exit Codes

| Exit Code | Name | Description |
| --- | --- | --- |
| `0` | OK | Window completed cleanly, time or task budget was reached without errors, or no eligible work remained. |
| `1` | STOPPED | Stopped early due to a stop rule violation or execution fault. |
| `2` | REFUSED | Preflight checks failed or arguments were invalid; no work started. |
| `3` | REPORT ERROR | Work completed, but the final JSON report could not be written to disk. |

## PR Merging

`stagemesh run-window` does not merge pull requests unless explicitly opted in.

In default PR-only mode (without `--auto-merge-ff`):
- Tasks landing work on `wave/staging` have pull requests opened against `main`.
- Wave PR branches are stacked across tasks and windows.
- PRs must be merged **oldest first** with a **normal merge commit** (never squash or rebase, which breaks the stacked branch history).
- After merging on GitHub, start the next PR-only window. It verifies the remote branch and updates a clean checkout before task selection.

## Interrupted Windows and `stagemesh doctor`

The window records lifecycle journal events (`window.started` and `window.finished`). If a run window process terminates abruptly (such as SIGINT, process kill, or machine crash), `stagemesh doctor` detects the interrupted state in its operational readiness report:

```text
operational readiness: ATTENTION
  needs attention: run-window <id> was interrupted (started, never finished)
...
last run-window <id>: INTERRUPTED (started 1.2h ago, never finished). Rerun `stagemesh run-window`: its preflight recovers dead executions and refuses, with the exact command, on any it cannot prove dead
```

Rerunning `stagemesh run-window` safely resolves the interruption: preflight automatically cleans up dead executions and resumes unfinished work where it stopped.


## Opt-in fast-forward merge and continue

The default remains PR-only. For a repository that authorizes fast-forward main
updates, opt in to parallel development with serialized, hosted-CI-gated landing:

```console
stagemesh run-window --duration 2h --concurrency 5 --auto-merge-ff --required-checks backend,web,contracts
```

Use `--tasks` to restrict the queue and `--max-tasks` to bound work. Each task is
implemented, validated and independently reviewed through the existing lifecycle,
then published as a PR. The window waits within its deadline for every named
hosted check and every observed check to pass on the exact candidate. The existing
supervisor merge policy still checks bound evidence, freshness, dependencies,
findings and independent review. Baseline CI failures are not waived in this mode.

The landing adapter rechecks the PR head, base, mergeability, clean tracked
checkout, queue admission and hosted results under the existing integration lock.
It proves ancestry and uses a literal-base Git lease (compare-and-swap) to push
the exact candidate to the integration branch. The lease uses Git's
`--force-with-lease=<ref>:<observed-base>` option, but history rewrites are prohibited
both by an ancestry check and mandatory server-side no-rewrite rules. A competing
push, even to an intermediate ancestor, refuses the update. It never squashes,
rebases, creates a merge commit, deletes
branches or resets work. The supervisor verifies the remote landing; local main
then fast-forwards before another batch is selected. Reports separately record
these authorized main movements and the merged PRs.

This mode requires PR publishing, positive concurrency and explicit required check
names. Up to `--concurrency` tasks develop together. The window waits for the batch
to exit cleanly before moving main; merges are always one at a time, in verified
Git ancestry order rather than task ID, completion time or PR number. Unrelated or
duplicate candidate heads fail closed before any batch member is merged.
PR publication also follows this ancestor-first order. A failed or expired
publication defers its descendants rather than exposing an incomplete stack.

Multiple pending same-repository wave PRs can resume before new work when every
canonical task is DONE with durable candidate, validation, review and staging
evidence, and their exact candidates form one ancestry chain. Each must be among
`--tasks` when restricted. The same supervisor policy rechecks each candidate;
no candidate reconstruction or refresh is performed to resume it. Unknown tasks,
ambiguous ownership or changed heads fail closed for reconciliation. A failed/missing check, changed head/base, dirty checkout,
queue pause, expired window or unverified landing retains the PR and stops the
window before dependent work. True design/security decisions remain human gates.
Resumed landings count against `--max-tasks`; publication commands are bounded by
the remaining deadline. A legacy partial stack containing a known undelivered
ancestor is refused rather than silently merging that task through a descendant.
Review evidence must cover all repository-required checks, including relevant
visual comparisons; this option never authorizes new screenshot baselines.

Replacement task PRs use the publisher's `wave/task-<id>-<candidate[:7]>` branch
when retaining an older task branch. Both delivery and pending-PR resume accept
only that exact candidate-derived suffix or the original task branch. The full
PR head SHA, latest durable candidate and normal supervisor gates still match.


### Stopping active provider work

From the project directory, `stagemesh --project . queue-control stop --terminate-running`
requests an audited stop. Updated task workers observe it while waiting for an
implementation or review provider, verify the identity of that worker's provider,
terminate its process tree, and reap it before releasing execution ownership.
An unverified identity is retained until the process exits; it is never killed by
PID alone. Partial workspace edits and the last accepted candidate are preserved.
Cancellation records `operator_stop`, without provider fallback, remediation, or
review approval. New stages, task admission, publication, and fast-forward landing
are blocked for the stopping run.

Without `--terminate-running`, stop drains the current stage before stopping;
pause leaves active work running. A subsequent `queue-control resume` enables a
new run and cannot revive an existing stopping run. Workers already launched from
an older installed runtime must finish before upgrading; installing this version
does not retrofit cancellation into an existing process.

If cleanup cannot be verified within its bounded wait, the runner reports a
cleanup failure and keeps the execution and claim for recovery. It does not
report a successful stop or admit more work; inspect `stagemesh doctor` before
using the explicit recovery controls.

### Required hosted protection

This mode is intentionally unavailable unless GitHub exposes active repository
rulesets with a visible empty bypass list, prohibiting non-fast-forward updates to
the integration branch and prohibiting updates/deletions of published task-head
branches. Fetch-and-merge exceptions on head branches are not accepted. Unknown,
hidden, bypassable, inherited or incomplete policy refuses before task execution.
StageMesh does not install or weaken rules. Classic protection must apply to
administrators too. Server-required status checks, including their expected apps,
remain enforced for the push credential. A required-PR/merge-queue rule is not
bypassed: such repositories must keep using PR-only mode instead.
Git URL rewriting (`insteadOf` or `pushInsteadOf`) and multiple push destinations
are unsupported in this mode; they refuse before any landing write.

This assumes trusted repository administrators keep protection policy stable
during the window. StageMesh rechecks observed policy and rejects changes, but
does not claim an atomic snapshot of all GitHub metadata, approvals or CI reruns.
See [Git's explicit lease semantics](https://git-scm.com/docs/git-push) and
[GitHub's active branch rules](https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch).

A durable intent binds repository, base ref, task, PR, expected base and candidate.
Restart discovery includes unfinished intents even when a landed PR disappeared
from the open-PR list. Recovery rechecks named CI, independent review and findings;
it never treats an external merge as proof those checks passed. Reports retain
each `landing_results` entry, separating `remote_landed`, `local_synced` and a
fully verified `merged` result. An uncertain acknowledgment or blocked local sync
stops the window before dependent work and retains the journal for reconciliation.

### Validation Environment Failures

A validation gate with an established launch failure (for example, an uncaught
missing nested executable) blocks the task on its first failure. Timeouts, missing
candidate imports and missing data files still receive bounded code remediation.
StageMesh preserves
the candidate and failure output instead of spending coding attempts on tooling
the task cannot change. Ordinary test assertions still follow code remediation.
Fix the gate environment or its checked contract before retrying the task.

Live start, result and heartbeat lines identify each execution's recorded actor,
including fallback providers; the preferred provider order is not proof of which
provider is currently running. If cleanup cannot verify ownership, the window
stops and retains the execution and claim for inspected recovery.


## Interrupted PR delivery

When a PR was requested but publication fails or is stopped by a safety guard, verified work remains `INTEGRATE/OPEN` with its candidate and evidence intact. The next normal window can finish delivery through the existing integration path. An unchanged, already-integrated candidate reuses its passing evidence; a changed integration target still follows the existing promotion and verification rules.

A publication retry reuses an existing open or merged PR only when its head and base match the verified candidate. Closed, conflicting, or ambiguous PRs are not recreated. A missing opener or publication failure is reported as a stopped window, not successful delivery. Explicit `--no-pr` and local integration retain their existing behavior. Main-movement, queue-control, and live or unknown ownership guards remain in force; retained ownership is never cleared to retry publication.


## Configurable CI Publishing Modes (`--ci-mode`)

StageMesh provides a configurable CI publishing strategy via `--ci-mode`:

- **`--ci-mode immediate` (default):** Maintains standard single-task publishing. Each completed task opens its own PR individually and triggers hosted CI runs for each candidate.
- **`--ci-mode batch`:** Combines compatible, independently implemented tasks within a wave into a bounded integration batch. Tasks run in isolated worktrees with conflict detection. When the wave finishes, only the terminal combined candidate is published to origin as a pull request. Intermediate completed candidates avoid opening redundant PRs and avoid triggering unnecessary hosted CI runs. Task-specific validation and independent review evidence are fully preserved for every candidate in the batch. If `--auto-merge-ff` is enabled, full required integration checks are run against the exact combined candidate before serial fast-forward landing. If any task in a batch fails, successful tasks remain intact on the staging ref and are handled independently without discarding verified work.

### Example

Run a 1-hour window with 5 concurrent workers in batch CI mode:

```bash
stagemesh run-window --duration 1h --concurrency 5 --ci-mode batch --auto-merge-ff --required-checks "linux,windows"
```

## Immutable workload admission

Projects may opt into queue-wide admission with a version-1 snapshot at
`.stagemesh/workload-preflight.json`. Before a run window refreshes provider
readiness, StageMesh checks the snapshot against the exact repository `HEAD`,
the existing read-only source cache, immutable Git scope manifests, accepted
dependencies, delegated-child inventory, explicit contracts, and task-type
capability descriptors. Any disagreement blocks the whole window. Delegated
parents and planning-only records are never executable.

Inspect the canonical snapshot without refreshing sources, contacting a
provider, running a task command, or writing the ledger:

```bash
stagemesh workload-preflight --json
```

An explicit `--snapshot PATH` is available for read-only operator inspection.
Unattended task selection and contract binding always use the canonical project
path. A project without that canonical file keeps legacy behavior.
