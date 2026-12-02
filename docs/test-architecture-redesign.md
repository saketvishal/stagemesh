# Test architecture and regression evidence

StageMesh has one authoritative complete-regression entry point:

```bash
python scripts/run_regression.py --report .stagemesh/regression-report.json
```

This command is distinct from component validation and the synthetic stabilization gate. A component run cannot claim complete-regression coverage.

The cross-platform hosted gate deliberately has two non-overlapping claims: Linux runs the complete catalog, while Windows runs `python scripts/run_regression.py --profile windows-essential` for the native-platform and real wall-clock tiers. The Windows report is machine-labelled `tier_subset` with `complete_catalog: false`; it can never be presented as a complete regression. Pull-request component plans still run on every operating system required by their audited component.

## Coverage contract

Before executing tests, the runner performs one canonical pytest collection, validates every node ID against the reviewed taxonomy, and constructs a duplicate-free tier partition from that live collection. It refuses to run when collection or classification has a missing, extra, duplicate, malformed, orphaned, or unclassified node ID. This permits a small reviewed node-level override to move host-sensitive evidence without collecting or executing the rest of its file twice. A successful verdict additionally requires the aggregate passed, failed, skipped, and subtest counts to equal the canonical collected count.

`src/stagemesh/test_taxonomy.py` is the reviewed file manifest. New or renamed test files fail closed until classified. The tier names describe execution and isolation contracts; they do not claim that every file is a pure unit test. After the file-level audit, tests are packed into deterministic runtime-balanced batches, with four batches per worker for unit, component, and soak tiers and eight for process-heavy integration. Only measured files above the ten-minute batch target are split, into stable contiguous node-ID ranges; this replaces the former blanket twelve-test sharding while retaining enough work stealing for slow files. The exact node-ID union is checked and native-platform tests run in bounded batches, one at a time.

When `--jobs` is omitted locally, the runner uses at most eight worker slots subject to the host CPU count. Isolation contracts also impose resource-group budgets so explicit higher job counts cannot run more than eight real Git/subprocess integration and soak lanes together. Host-sensitive native work and wall-clock acceptance tests each have explicit serial tiers. Planning uses the same limits and eight integration batches per worker (four for lighter parallel tiers), keeping each process-heavy lane bounded without returning to hundreds of tiny shards. Measured 24-worker, 16-worker, and mixed 16-slot/eight-process-heavy runs all saturated Windows process creation and produced clustered 900-second lane timeouts; using every logical CPU or applying one global high-concurrency number is explicitly rejected. Hosted jobs pass an explicit reviewed worker count for their runner size, but cannot exceed the audited resource-group limits. Historical Windows phase durations are scheduling hints only: they are provenance-labelled in the taxonomy, are included in the catalog digest, and never substitute for current collection or result evidence. Unknown files fall back to live node counts.

## Bounded serial batching amendment

A serial tier limits simultaneous execution, not total batch count. Pack non-parallel tiers into deterministic balanced batches using the existing per-file runtime hints and live node-count fallback. The number of batches is the smaller of the planning-unit count and the ceiling of total estimated weight divided by the smaller of the ten-minute batch target and that tier's existing timeout, with a minimum of one. Retain stable per-file shards and exact canonical node-ID union. Every resulting lane keeps `parallel_safe: false`, the same resource group, a maximum of one concurrent worker, and the unchanged per-lane timeout. Small serial collections remain one batch. Unknown runtime estimates remain estimates, never pass evidence.

This supersedes the single native-batch requirement only. It does not lengthen deadlines, change assertions, remove tests, change taxonomy classifications, parallelize native or timing work, or relax the 1,800-second Windows acceptance bound. Resume identity includes the changed execution-plan digest. Required acceptance covers small collections, oversized native and timing collections, deterministic packing, duplicate-free full accounting, preserved timeouts, and actual serial scheduling.

The trigger was PR #885 run 46792896310: the native batch exhausted its 600-second timeout after 206 test outcomes. The preceding passing run 46790035507 already needed 549.3 seconds for that batch. These are scheduling observations, not permission to accept a partial run. The repair must pass new exact-head Linux complete-catalog and Windows platform-subset runs.

## Isolation and safety

Each worker receives separate temporary, home, user-profile, application-data, Git configuration, and port-base state. Ambient provider and GitHub credentials are removed. Commands are fixed argument lists with no shell interpolation. Cleanup validates its target before recursive removal and fails visibly if cleanup cannot complete.

A repository-scoped operating-system file lock rejects overlapping complete runs across worktrees that use this runner. This matters because simultaneous Git/process-heavy regressions distort deadlines and performance evidence. When the parent handles an interruption, it terminates registered subprocess trees, cancels queued lanes, cleans worker roots, and writes a partial report. Completed-lane records already appended to the journal remain durable even when the host terminates the parent before final report writing.

## Identity-bound resume and evidence

`--journal PATH` writes append-only lane completion records. `--resume` is accepted only when commit, dirty-tree digest, manifest digest, isolation-policy fingerprint, interpreter, operating system, and dependency hashes match. Passed lanes without complete result counts are rejected. An existing journal is never overwritten implicitly.

`--report PATH` writes bounded JSON containing:

- exact run identity and tree state;
- exact canonical node-ID inventory, count, and SHA-256 digest;
- per-tier and per-file collected counts;
- per-lane duration and outcome;
- the 50 slowest individual tests, aggregated across setup, call, and teardown phases;
- aggregate accounting and coverage equality;
- failure output capped at 20,000 characters per stream (passing output is omitted).

Hosted full mode runs this entry point once on Windows and once on Linux and uploads the report, journal, and audited validation plan. Main-branch push remains the previously established bounded smoke path; scheduled, manual, merge-group, and cross-cutting pull-request plans retain full mode. Operator and audited component modes remain separate.

## Measured evidence and claim boundary

The last accepted pre-redesign complete local Windows baseline is bound to commit `123aa659`: 4,276 collected outcomes (`4247 passed, 3 skipped, 26 subtests passed`) in 6,451.68 seconds on Windows. That record did not retain trustworthy per-file durations, so no baseline slow-file ranking is claimed.

An exact clean run of candidate `3e4ec444` rejected the initial 24-worker policy. It collected 4,334 node IDs, then produced one contention-sensitive soak failure and thirteen 900-second integration/component timeouts in its first 36 of 164 lanes. The run was deliberately interrupted rather than spending another hour after the verdict was already irrecoverably failed. Its append-only journal was preserved; Windows console interruption exposed and led to a separate process-group and responsive-parent fix. This is negative evidence, not an accepted performance result.

On the same machine, the isolated Git/process hotspot `test_provider_timeout_falls_through_and_is_scoped_to_the_task` took 49.82 seconds on clean `3e4ec444`. Combining workspace status/HEAD observation, resolving worktree Git directories without a subprocess, collecting identity config once, caching repository detection against the local-config digest, and removing redundant object probes reduced the same test to 31.96 seconds (35.9%). The optimized candidate also passed 117 focused identity/ownership tests, 35 contract tests, the exact failed soak file's 57 tests, and a real Windows Ctrl-Break partial-report test. These focused results justify the implementation direction but do not replace a complete exact-head run.

The first clean 16-worker run of `909c8f4` collected 4,338 node IDs and rejected one remaining taxonomy assumption: a real Windows process-identity recovery test in `test_continuous_driver.py` failed only while its 57-test file ran concurrently with other process-heavy lanes, then passed alone in 0.82 seconds. The file is therefore classified with the bounded serial native-platform tests; its process-liveness and child-reaping contract is not weakened or mocked. The failed journal also showed that retaining only the tail of pytest output can discard the traceback when full duration reporting follows it, so failed records now preserve bounded prefix and suffix evidence.

The next clean 16-worker run of `4d0ba67` proved that the problem was broader than that file: three integration timing assertions inflated from a required sub-15-second bound to 25–65 seconds, while five other integration lanes timed out together at 900 seconds. Those assertions pass outside the saturated run. This rejects a single global 16-worker budget and motivates the shared eight-worker external-process resource group; deadlines and functional assertions remain unchanged.

The first resource-group run then exposed a catalog error rather than a scheduler failure: `test_regression_architecture_acceptance.py` was labelled deterministic even though it exercises real process groups, timeouts, repository locks, collection subprocesses, and cleanup. It is now native serial, and its nested real-runner test explicitly inherits the installed pytest import root while retaining the worker's isolated environment.

The exact native-tier run on `57cf720` accounted for all 219 tests but exposed the same import-boundary issue in four crash-fence children: those tests intentionally replace `PYTHONPATH`, while worker-isolated `APPDATA` also moved Python's user package base. Workers now pin `PYTHONUSERBASE` to the active interpreter's installed user base, independent of isolated HOME and AppData; a dedicated acceptance test replaces `PYTHONPATH` and proves a nested child can still import the runner dependency.

The corrected exact native-tier run on `faf3cb1` passed: 218 passed, 1 skipped, all 219 collected outcomes accounted, in 362.19 seconds. This is accepted evidence for the serial native lane only; it does not substitute for the complete exact-head regression.

The complete run on `a023201` then rejected the remaining mixed-concurrency and packing policy: all eight integration lanes timed out together at roughly 902 seconds, followed by a component timeout, even though the external-process group cap itself held. The default is therefore eight total workers, and planning uses four lanes per worker and tier so process-heavy batches retain bounded size and work stealing. No deadline was lengthened.

The eight-worker run on `33f5a12` passed every first-wave integration lane that had previously timed out, but rejected one final taxonomy assumption: two sub-15-second assertions in `test_provider_outage_recovery.py` took 32–38 seconds while sharing the host, then the complete file passed alone (13 tests in 33.37 seconds). That file is now in an explicit serial-timing tier; its real clock and timing bounds are unchanged.

The corrected exact serial-timing tier on `751c460` passed all 13 outcomes in one lane, with complete accounting, in 61.37 seconds. This is accepted evidence for that tier only; complete acceptance still requires the full exact-head report.

The first exact full run on `31d57e7` passed its first thirteen lanes, including five process-heavy integration lanes, then rejected two functional delivery tests in `integration-batch-29`. Both failures exhausted incidental 20/30-second wall-clock deadlines while their real Git operations were contending with seven other process-heavy workers; the same exact tests passed alone in 14.74 and 29.46 seconds. The runner was deliberately interrupted after the verdict, and process inspection confirmed no regression workers survived.

Those tests are not performance assertions: they prove exact-candidate landing, independent review, stacked ordering, red-CI refusal, and later retry. The delivery implementation now accepts an injected clock and sleeper while defaulting to real time in production. Functional success and simulated-wait tests use a local deterministic clock instead of patching Python's shared `time` module. Explicit deadline, missing-check, pause, and partial-landing tests remain unchanged. The complete controlled-merge and fast-forward files then passed all 92 tests in 268.20 seconds, down from 545.08 seconds in the immediately preceding run (50.8%), with measured per-file testcase totals of 85.502 and 181.668 seconds. These measurements replace the prior scheduling hints, which had been contaminated by global fake-time mutation. This is focused evidence only; it does not satisfy the complete-run target.

A repository-wide audit found the same shared-standard-library mutation in persistence timing, validation deadlines, continuous-driver waiting, and provider cooldown/outage tests. Their fakes now replace only the owning StageMesh module's clock object, so pytest and unrelated modules retain the real clock. Provider waiting has an explicit injected clock/waiter seam: production defaults to `time.time` and the runner's interruptible `Event.wait`, while the recovery test advances only logical cooldown time. The five affected recovery/control modes passed in 45.48 seconds without the former host-speed `<15s` assertion; they still prove exact cooldown bounds (at most 2.5 logical seconds), zero pause/finite waiting, at most one 50ms stop poll, claim cleanup, retry counts, final task state, and durable provider-wait history. The complete provider-outage file then passed all 13 tests in 94.23 seconds. Focused measured scheduling hints were updated for the four affected non-trivial files. The serial provider-outage file remains a real-Git contract and is not promoted to parallel-safe execution.

The next exact run on `fd683bf` passed 19 lanes before `integration-batch-27` reached its unchanged 900-second timeout after printing progress for roughly 106 of 107 tests. The final test passed alone in 11.86 seconds, proving the failure was aggregate lane size rather than a functional hang. Integration packing therefore uses six batches per worker while lighter parallel tiers remain at four. The rebuilt real plan has 48 integration lanes; the formerly last test is now in a 23-node lane estimated at 345.025 seconds. Timeouts and assertions remain unchanged. This packing evidence is structural only until another complete exact-head run passes.

The six-batch run on `3f6b116` passed 50 lanes before one workspace-ownership test observed a killed owner as still active/unknown under high Windows process churn. The exact test passed alone in 5.70 seconds. All six tests that create, kill, and classify the same real owner process are now node-level native-platform overrides; the other 70 workspace-ownership tests remain parallel integration coverage. This isolates the PID-reuse/process-death contract without serializing the whole file or weakening its fail-closed identity assertion.

The exact run on `6801ac4` passed 20 lanes before `integration-batch-37` reached 902.2 seconds. Its partial pytest output exposed three delivery failures before timeout; the three exact tests passed together in 40.30 seconds without parallel load. Each still used an incidental real-time 20-second functional deadline. They now use the existing injected delivery clock, with production defaults unchanged. Packing uses eight integration batches per worker, producing 64 integration lanes and isolating the measured 181.668-second fast-forward file in its own lane instead of combining its 61 tests with roughly 90 unrelated tests. This remains focused evidence until a new exact committed-head run passes.

The next exact run on `4c7d0f0` passed 26 lanes before a controlled-landing contract failed after 30.98 seconds of real Git work against its incidental 20-second functional deadline. The failed exact contract had already passed in the complete delivery-file validation, so this is host-contention evidence rather than permission to relax the product deadline. An audit found the remaining functional delivery tests that still passed real wall time into the injected merger seam; they now use a fixed logical clock. The explicit missing-check, unknown-mergeability, and deadline contracts retain advancing logical clocks and their exact bounds, while production continues to default to the real clock. The complete controlled-merge and fast-forward files then passed all 92 tests in 426.41 seconds.

The clean exact-head Windows run on `5d705cb` was stopped at the 1,800-second performance limit with no failures: 54 of 150 lanes, 3,011 passed tests, and 2 skipped outcomes had completed, consuming 13,010.2 aggregate worker-seconds, while 1,327 tests remained. Only 1,389.8 worker-seconds of theoretical eight-worker capacity remained under the target. This proves that repacking cannot make the duplicated complete Windows catalog meet the target. The gate therefore uses the taxonomy for its intended purpose: complete portable coverage once on Linux, plus the exact native and real-time Windows evidence that Linux cannot provide.

The redesigned candidate must not be described as meeting the performance target until exact committed-head reports show all of the following:

- the Linux report covers the complete canonical catalog with every outcome accounted for;
- the Windows report covers exactly the native-platform and serial-timing partition, is labelled incomplete-catalog platform evidence, and accounts for every selected outcome;
- neither report has a failed or timed-out lane;
- the Windows essential run completes in at most 1,800 seconds;
- no competing StageMesh regression process ran during either measurement.

Until both reports exist, the performance result is **OPEN**, not passed. A Windows tier-subset report cannot replace Linux complete-catalog evidence, and a Linux report cannot replace native Windows evidence.

## Independent acceptance

`tests/test_regression_architecture_acceptance.py` covers taxonomy rejection, collection mismatch and duplication, Windows path parsing, worker isolation, unsafe cleanup refusal, subprocess termination, timeout propagation, interruption, overlapping-run refusal, bounded report output, stale resume rejection, result-count reconstruction, and live canonical-versus-tier collection equality. `tests/test_ci_workflow_policy.py` independently checks that hosted full mode has one authoritative regression invocation per operating system and publishes its evidence.
