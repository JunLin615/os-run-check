# Single-host acceptance procedure

The dedicated profile needs measurements on an idle Linux test account before review. Workstation remains the default. There are **no live results** in this guide. No real repository workload, command text, environment, output or machine name belongs in a published report.

## Check the experiment offline

```bash
python3 -B -m unittest -q test_check_pool test_bench_host
python3 -B bench_host.py --submitters 32 --teams 2 --variant combined
```

The second command prints a plan. One batch submits a fixed mix of short arithmetic, a known negative result (exit 23), sustained integer sums and three 64 MiB allocation bursts per memory check. Each team gets the same mix. The CPU check divides exactly the same sums across the granted workers. A unit replay or a plan provides no host measurements.

## Prepare one isolated host

Use an approved idle, unprivileged test account with the [Linux prerequisites](../README.md#try-it), Git, a clean checkout, a working user manager and no unrelated jobs. Use a host with at least 16 GiB available **above** the configured reserve, enough CPU for two workers and delegated memory, CPU and PID controllers. Clear scheduler overrides. Run from the checkout, outside the wrapper. Confirm the revision implements the v1 job request, worker grants, event schema, profiles, small-job policy and team weights before comparing all variants. Mark unavailable variants skipped.

```bash
git status --porcelain
rev=$(git rev-parse HEAD)
./run-check --status
out=$(mktemp -d)
```

Keep all reports outside the checkout. Record effective limits, kernel, Python and systemd versions, physical core count, allowed logical CPUs, quota, initial pressure and memory headroom locally. Never infer physical cores from execution slots. Do not mix revisions, machine sizes or dependency environments within a comparison.

Before timing work run the [live smoke checks](../smoke_live.py) separately. They exercise foreground I/O, a nonzero exit, concurrent callers and deliberate interruption of their own disposable wrapper. Require an orphan guard result with confirmed removal and an idle pool before proceeding. Exclude these checks from timed throughput.

```bash
python3 -B smoke_live.py -v
./run-check --status
```

## Run one batch at a time

Supplying `--idle-revision` explicitly opts into a live run. Start with the isolated reference. It issues four jobs in sequence. Other batches issue one job per submitter. 32 callers are at most 32 concurrent foreground submissions. Neither caller count nor simultaneous payload count measures the number of agents in a deployment.

```bash
python3 -B bench_host.py --idle-revision "$rev" --submitters 1 > "$out/ref.json"
python3 -B bench_host.py --idle-revision "$rev" --baseline "$out/ref.json" \
  --submitters 8 --teams 1 --variant workstation > "$out/ws-8.json"
```

Inspect both reports before scaling. Repeat the second command with distinct output names for (8, 1), (16, 1), (32, 1) and (32, 2). The last pair has two teams of 16. Run the following variants at identical submitter counts. Compare each isolated change to the workstation row, then evaluate their interaction in the combined row.

| Variant | Profile | Change from the workstation request |
| --- | --- | --- |
| workstation | workstation | serial v1 request, default memory |
| small | workstation | known normal families opt into small grants |
| parallel | workstation | CPU family requests one or two workers |
| weighted | workstation | equal explicit team weights |
| dedicated | dedicated | same requests under the dedicated budgets |
| combined | dedicated | small grants, worker requests and equal team weights |

For changes in the shared profile or weights, drain **all** clients first. Check for zero tickets, scopes and residual guards. Wait for the previous slice to disappear or use another approved idle account with identical limits. A mismatch is a failed preflight. Never change limits on a running slice. Keep host and input conditions fixed, rotate variant order across repeats and record at least three matched repetitions before comparing medians and ranges. Recalibrate the reference after host changes.

## Stop and roll back

A batch caps queue and execution time at 45 seconds each with a 120-second outer wrapper watchdog. It never retries. Before and after the batch the harness checks for busy slots, queued tickets, CPU PSI at least 10%, full memory PSI at least 0.4% or full I/O PSI at least 2%. These are point samples. Independently monitor pressure, thermal headroom, responsiveness and free memory during the batch. Abort further work on contention, unrelated activity, pressure, high events, OOM, a timeout, a mismatched result, missing records, cleanup failure or any nonzero harness exit. An interrupted run needs reconciliation before retry. Never start the next batch just because the wrapper exited.

Stop submissions, allow outstanding work and guards to drain, confirm scopes and tickets are gone with `--status`, and reconcile terminal events and guard results. Investigate unresolved attempts with the operator. Avoid signals to unrelated workloads. Return to the default workstation invocation on a fresh idle pool and rerun the small smoke checks. No persistent policy is installed by the harness.

## Interpret the measurements

- Only a unique matched start/finish pair with complete counters, a matching team, family and class, the expected value and exit status, and no OOM earns one validation. The verified negative case counts as useful feedback. An unverified observation requires diagnosis. Its cause could be infrastructure, missing evidence or an unexpected payload outcome.
- Rates use first submission to last wrapper return. First feedback is the earliest verified return. Wait uses recorded `wait_s` by class, P95 uses nearest rank. Service slowdown divides each recorded `wall_s` by that family's isolated workstation service time. A single reference can be noisy. Repeat the calibration and retain the range.
- `peak_submitters` measures overlapping wrapper calls. `peak_payloads` counts overlapping verified child intervals on the same monotonic clock. A failed batch can undercount running jobs. Report verified count and last feedback by team, compare equally sized teams and investigate a persistently slower team.
- `throttled_us` counts cgroup throttled time. Missing counters stay unknown. Report high events, OOM kills, guard removals, lingering scopes, interruption results and manual retries separately. Release criteria should include identical correctness, no leaks, no regressions beyond agreed latency and slowdown targets, and a measured improvement in useful throughput. A passing batch alone never changes defaults.

## Anonymized result template

Publish only reviewed aggregate values. Use one row per variant, count and repetition. Use `unknown` for missing counters and record skips separately from measurements. Keep the local JSONL private.

| Revision | Evidence or skipped prerequisite | Profile/change | Teams × submitters | Observed submitter / payload peaks | First feedback s | Light and normal wait P95 / max s | Verified / trials (negative) | Verified / h |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| pending | no live host measured | — | — | — | — | — | — | — |

Add the matched reference identifier, service slowdown by family, CPU-hours (`cpu_us / 3.6e9`), throttle time, high events, OOMs, manual retries, team completion spread, cleanup evidence, interruption outcome, differences in verified results, measured range and the review decision. Attach constraints and known gaps. Store simulation results in a separate table.
