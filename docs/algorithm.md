# Scheduling policy

The tables describe a full-size workstation. See [worker limits](policy.md)
for ancestor constraints, smaller budgets and the opt-in dedicated profile.

The [Python implementation](../check_pool.py) combines a file-backed waiting queue, Linux pressure readings and kernel-enforced limits. Each caller supervises its own command. All callers for one Linux user share `osruncheck.slice` and `~/.local/state/os-run-check/`. Keep the state directory on a filesystem that supports local advisory file locks and atomic rename.

## One admission

1. **Classify the command.** The [wrapper](../run-check) bounds common worker settings. `classify` recognizes direct commands, simple `uv run` prefixes, `python -m`, focused tests, browser checks and build tools. Unknown commands default to normal. `demand` returns a target and a minimum.
2. **Publish a ticket.** The caller locks a file, writes priority and memory demand, then renames it into the queue. The name carries a monotonic timestamp, lane and unique unit name. A caller dropping its file lock leaves a stale ticket that another caller can discard.
3. **Prepare CPU counters, then take the admission lock.** A cold caller measures idle time outside the lock. Under the lock one caller publishes a fresh measurement, inspects outstanding tickets, live scopes, pressure and resource reservations and identifies one feasible ticket. If another caller owns the winner, the current caller yields and retries with its original ticket.
4. **Recheck the winner.** The winning caller adjusts the quota, rereads the queue and repeats admission under the same lock. It holds the lock through scope creation until the memory limit is visible or the launcher has exited. Only after seeing the requested limit can it write a one-use launch permit. The inner supervisor checks the caller identity and consumes that permit before executing the command. A missing permit, dead caller or failed scope setup prevents launch.
5. **Supervise the command.** Other callers can now admit more work. A running command keeps its own memory cap even if conditions change. The shared CPU quota can move during execution.

## Which job goes first?

A single team uses time order with a 10-second credit for light work and a 28-second credit for joint work. After 45 seconds a request joins the oldest tier and loses the synthetic credits.

For multiple teams, `ordered` compares age tier, then joint versus ordinary work among younger requests. Within a tier it favors an empty light lane, fewer running jobs from the same team in that lane, and the team that has waited longest since its last admission. The single-team ranking breaks remaining ties.

The selection loop can skip a job that does not fit. When an older regular job needs memory, younger regular jobs can be held back while reservations drain. A small light check can still use reserved space. A busy queue cannot evict a running job.

Opt in to [weighted team shares](team-shares.md) to compare active CPU grants,
memory reservations and job counts. In this mode, once a request has aged,
younger jobs wait for it to start or leave the queue, including light jobs.

## Memory accounting

`memory_profile` reserves one quarter of `MemTotal`, rounded up to whole GiB and capped at 16 GiB. The maximum exact request is the smaller of 20 GiB and the remaining whole GiB on the host. At least 2 GiB must remain after the reserve. `--status` shows the computed values. The 24 GiB pool ceiling is an upper bound on all managed scopes together.

For each active scope, obtain its hard limit and current anonymous plus shared memory from cgroup v2. Compute the additional amount it could still consume. File cache gets no credit in this growth calculation.

```text
committed = sum(hard_limit)
growth    = sum(max(0, hard_limit - anonymous - shared_memory))
room      = MemAvailable - host_reserve - growth
grant     = floor_GiB(min(24 GiB - committed, room, requested_target))
```

The job waits if the grant falls below its minimum. An exact request has equal minimum and target and is never reduced. `OS_CHECK_MEMORY_GIB` takes precedence over the older `OS_W2_MEMORY_GIB` hint.

For example, two scopes with 8 GiB limits and 3 GiB of counted use each have 10 GiB of possible growth. With 32 GiB available and a 16 GiB reserve, a new request has at most 6 GiB of host room and 8 GiB of pool room. A flexible normal request can fit. An exact 8 GiB request waits. Additional light-lane reservations can reduce the flexible grant further.

The regular lane ordinarily protects one 2 GiB light reservation and can protect a second when light work is waiting. An aged job can use the last available capacity when the pool is empty. Hosts with less than 6 whole GiB of usable capacity also relax this reservation for the first regular job. Under contention a flexible normal job can target 5 GiB, or 4 GiB when five or more normal slots are competing in elastic mode. Flexible heavy jobs can target 10 GiB.

## CPU and simultaneous jobs

`prepare_cpu_sample` reads two `/proc/stat` counters about 220 ms apart outside the admission lock, including during periodic retuning. Cold callers may sample concurrently. Under the lock, writers atomically publish the newest complete delta to `cpu-sample`. Readers accept intervals of 180–1000 ms ending at most one second ago on the monotonic clock. A short remaining queue budget skips the sampling sleep. If the sample is absent, stale, malformed or the counters have reset, `tune` assumes zero idle CPUs. This conservative fallback can delay wide jobs.

`tune` reads current 10-second pressure stall information (PSI) averages on each decision. CPU uses the `some` line. Memory and I/O use `full`. Values are percentages of elapsed time, independent of CPU utilization.

Run `python3 -B test_sampler.py` to replay an abundant-capacity burst. All submissions arrive at zero. The synthetic clock charges one millisecond per scope handoff and no cost for other work except sampling. Start latency ends at the call to spawn. These measurements isolate serialization. They exclude real systemd startup, polling jitter, file I/O and resource contention.

| Jobs | 5.1 cumulative lock ms | Cached cumulative lock ms | 5.1 last start ms | Cached last start ms |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 221 | 1 | 220 | 220 |
| 16 | 3536 | 16 | 3535 | 235 |
| 128 | 28288 | 128 | 28287 | 347 |

The first start remains at 220 ms. The 5.1 columns follow from charging a 220 ms sample under the lock for each winner.

| First matching CPU condition | Shared quota |
| --- | --- |
| At least 8 CPUs idle, host CPU PSI at least 10%, and slice CPU PSI at least 60% of host CPU PSI | 600% |
| Fewer than 2.5 CPUs idle or CPU PSI at least 25% | 150% |
| Fewer than 6 CPUs idle or CPU PSI at least 10% | 300% |
| Otherwise | 600% |

The first condition avoids a feedback loop when throttled jobs contribute much of the measured CPU pressure. The separate admission guard still applies. Running supervisors try to retune every 10 seconds. A waiting caller can also refresh a reduced quota under sustained pressure.

| Baseline admission condition, first match | Regular | Light | Total |
| --- | ---: | ---: | ---: |
| CPU PSI at least 55% or memory PSI at least 2% | 0 | 0 | 0 |
| Quota below 300%, CPU PSI at least 25% or memory PSI at least 1% | 1 | 2 | 2 |
| Quota below 600%, CPU PSI at least 10% or memory PSI at least 0.4% | 3 | 3 | 4 |
| Otherwise | 4 | 6 | 7 |

`memory_mode` and `elastic` refine this table before `select` examines tickets.

- **Guard.** Stop admissions at CPU PSI of 55%, less than 2 GiB of host room, or 22 GiB of current slice use.
- **Correlated memory stalls.** When host memory PSI reaches 1%, compare it with slice PSI. If slice PSI is at least 70% of host PSI, host room is at least 6 GiB, current use is at most 20 GiB, I/O PSI is below 5%, CPU PSI is below 25% and quota is at least 300%, limited admission may continue. Correlation alone cannot establish which job caused a stall.
- **Limited admission.** Under those conditions, new jobs are capped at 4 GiB. At host PSI of 2% or higher, one light slot can remain available alongside two regular slots. At 10% or higher, allow only one light job up to 2 GiB unless the backfill conditions below hold.
- **Backfill.** For correlated host memory PSI from 2% to below 25%, allow up to three regular jobs and one light job with a 600% quota, CPU PSI below 5%, I/O PSI below 2%, slice use at most 14 GiB, at least 32 GiB available and at least 10 GiB of room. Targets above 8 GiB are excluded, and new grants cannot exceed 5 GiB.
- **Elastic expansion.** At the highest baseline capacity, allow a fifth regular slot for normal work if CPU PSI is below 8%, host and pool memory PSI are below 0.2% and 0.5%, I/O PSI is below 2%, current use is at most 16 GiB and room is at least 6 GiB. Allow a sixth with CPU PSI below 4%, current use at most 12 GiB and room at least 8 GiB. The combined ceiling stays at seven.

The pool has a 576-task limit. New light scopes need room for 96 tasks, regular scopes for 160. Existing scopes contribute observed current or peak task counts with a minimum allowance of 32 for light work and 64 for regular work. Admission also checks the current task count of the entire slice.

## Execution and cleanup

The pool uses CPU weight 10 and disables additional swap. Light jobs have CPU weight 20, a one-CPU ceiling and 96 tasks. Other jobs use weight 10 and up to 160 tasks. Each job sets `memory.high` to 75% of its hard limit. GNU timeout gives the command 600 seconds plus 10 seconds of termination grace. A 630-second scope lifetime provides a second limit.

Each command starts one temporary user service before running its payload. The service watches that specific scope by name and cgroup inode. It checks both supervisor PIDs against process start ticks. If either supervisor dies, the guard waits two seconds, rechecks the scope, and asks the user manager to stop the surviving group. The guard service expires after 650 seconds.

The guard samples cumulative memory-stall time about every two seconds. A job is stopped for memory thrashing only after 30 consecutive seconds satisfying all of the following conditions.

- Job full stalls cover at least 60% of the interval.
- Pool full stalls cover at least 10% of the interval.
- The job's local `high` event count rises.
- Current job memory reaches at least 97% of `memory.high`.

A healthy sample or an interval outside 1–5 seconds resets the timer. A stopped job is a failed attempt.

## Read the event log

`peaks.jsonl` is append-only. Each line is one event. Timestamps are UTC. Group by `scope` before counting jobs.

See [wait attribution](timing.md) for the per-ticket decision snapshot, poll counts and the precision of the wait breakdown.

| Event or field | Interpretation |
| --- | --- |
| `started` | Admission and launch. Pressure, queue size, limits and memory readings are sampled at admission. |
| `finished` | Command outcome. The admission fields are repeated. `wall_s` excludes queue time. |
| `deferred` | The queue deadline expired before launch. |
| `guard-stop`, `guard-result` | Reason for stopping one scope and the outcome. An orphan may have no `finished` event. |
| `peak_bytes`, `cpu_us` | Cgroup memory peak and cumulative CPU time in microseconds. Inspect `final_counters` for completeness. |
| `sampled_peak_cores` | Largest observed CPU-time delta divided by elapsed time. Brief jobs can have no sample. |
| `available_bytes`, `pool_bytes` | Host available memory and current slice usage at admission. These are snapshots and cannot establish a whole-host peak. |

The [versioned event guide](events.md) defines opaque identities, cancellation and failure records, partial counters and local rotation. Never commit real event logs or copy the private state directory into a repository.
