# Local job events, version 1

The foreground scheduler appends one JSON object per line to
`~/.local/state/os-run-check/peaks.jsonl`. Each writer holds an exclusive
file lock. A new writer terminates any torn final line before appending.
Readers should ignore malformed lines, count them in diagnostics and defer
reading an unterminated tail. Rotation during a write can split one attempt
across files.

## Identity and privacy

`event_version: 1` identifies the schema. Existing 5.1 lines without this
field retain the same units and event names. The older `version`, `revision` and `release`
describe the scheduler. `utc` is an ISO 8601 timestamp with a UTC offset.
Durations come from a monotonic clock, so a wall-clock adjustment cannot
produce a negative measured wait.

Use `scope` to join a local attempt, including guard events. It embeds a
lane, a short public team and a random UUID. By default `job_id` and `attempt_id`
both use the UUID suffix. For explicit retries keep the same job ID and
supply a fresh attempt ID. `run_id` can group related jobs. IDs are optional
opaque tokens of 1–64 characters. `team`, `family` and `size_band` are
short public labels of 1–24 characters. Both forms start with a lowercase
ASCII letter or digit and allow lowercase letters, digits, underscores and
hyphens thereafter.

Use a small fixed vocabulary such as `focus` and `small` for comparable
work. Generate random identifiers independently of inputs. A valid label
can still contain sensitive information, so never put filenames, secrets,
customer names, commands or encoded inputs into these fields. The scheduler
only emits allowlisted fields, including inside wait snapshots. It never
derives an identifier from a command, path or output. The automatic
`tool` field has a fixed vocabulary and collapses unfamiliar executables
to `other`. Group reports by family, class or team. Keep high-cardinality
IDs for joining attempts.

## Lifecycle

| Event | Meaning |
| --- | --- |
| `started` | The launcher was submitted. A scope or payload can still fail during setup. |
| `finished` | The launcher returned. Inspect `child_started`, `exit` and `termination` together. |
| `deferred` | No launch occurred. The wrapper returned 75. |
| `cancelled` | The foreground process observed a keyboard interruption. A guard may still be cleaning up. |
| `failed` | The foreground scheduler raised an infrastructure error. Exception text is excluded. |
| `guard-stop`, `guard-result` | A guard attempted cleanup. Check `reason`, `removed` and `stop_exit` for evidence of success. |

Treat duplicate records for the same scope and event once. Prefer the
terminal record's counters. Guard counters are snapshots and must never be
added to another reading for that scope. A start without a terminal event is
incomplete even after a successful guard cleanup. Abrupt death, disk errors
or rotation can lose events. A terminal event without a start can provide
its own counters but cannot establish when the launch occurred.

A known pre-launch refusal has `child_started=false`. A confirmed command
status has `child_started=true`, even if the status is 75. Missing evidence,
including a missing supervisor record or ambiguous GNU timeout codes
125–127, leaves the field null or absent. `termination` distinguishes a
successful completion, cancellation, deferral, scheduler failure, a guard
trip or a failing run with observed OOM kills. Exit 124 is tagged
`timeout-or-status` because a child can return that code too. Other
unexplained failures remain `unknown`. Only the test harness with a
known expected status can score an expected failure as valid feedback.

## Units and completeness

| Fields | Interpretation |
| --- | --- |
| `workload`, `profile`, `priority` | Scheduling class, host profile and queue priority. |
| `cpu_min`, `cpu_preferred`, `cpu_max`, `granted_cpus` | Requested range and actual logical CPU allocation when reported. A serial default alone does not prove a kernel quota. |
| `floor_gib`, `requested_gib`, `expected_gib`, `limit_gib` | Minimum, target, optional expected use and enforced ceiling in GiB. |
| `estimate_s`, `timeout_s`, `queue_s` | Optional execution estimate, execution limit and queue deadline in seconds. |
| `wait_s`, `wall_s` | Queue wait and elapsed execution in seconds. `wall_s` includes setup from the launch attempt. |
| `initial_cpu_percent`, `cpu_limits_percent` | Shared slice quotas. 100% corresponds to one logical CPU of execution time. |
| `cpu_us`, `user_us`, `system_us`, `throttled_us`, `nr_throttled` | Cumulative CPU, user, kernel and throttled time in microseconds, plus number of throttled periods when available. |
| `peak_bytes`, `peak_tasks`, `high_events`, `oom_kills` | Scope peak memory, optional task peak and kernel event counts. |
| `host_cpu_psi`, `host_mem_psi`, `pool_mem_psi`, `io_psi` | Pressure averages in percent at admission. Available and pool memory samples are bytes. |

`final_counters=true` requires a final supervisor reading with total,
user and system CPU, peak memory, high events and OOM kills. Optional
counters can still be missing. With `false`, surviving measurements may
come from earlier polls. Treat absent values as unknown and avoid learning
smaller budgets from partial observations.

## Retention

The file stays local and grows until the account owner rotates it. Between
runs, after all guards and submissions have stopped, rename it within the
private state directory and let the next invocation create a fresh file.
Retain only the evaluation window needed, delete expired rotations under the
account's policy and keep the directory out of source control and uploads.
