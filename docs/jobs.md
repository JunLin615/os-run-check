# Local job requests

Set `OS_CHECK_JOB` to one JSON object for a foreground command. The wrapper
consumes no new command-line options. After the optional `--` and the executable,
all arguments belong to the child, including scheduler-looking flags.

```bash
OS_CHECK_JOB='{"version":1,"team":"alpha","memory_gib":6,"queue_s":30}' \
  ./run-check -- python3 -m unittest -q test_check_pool
```

This request needs exactly 6 GiB and waits at most 30 seconds for admission.
With just `{"version":1}`, CPU settings are serial, the command classifier
chooses a lane and the legacy environment can supply defaults.

## Version 1

All numbers are JSON integers. The object is limited to 4096 UTF-8 bytes.
Unknown fields, duplicates, nulls, invalid ranges and unsupported versions
fail before publishing a ticket. Invalid requests return 64.

| Field | Meaning and default |
| --- | --- |
| `version` | Required, exactly 1. |
| `class` | `auto`, `light`, `normal` or `heavy`. Auto uses the existing argument classifier. |
| `team`, `priority` | Scheduling label (default `default`) and `standard` or `joint`. A label confers no privileges. |
| `cpu_min`, `cpu_preferred`, `cpu_max` | Logical CPUs in nondecreasing order, each 1–65536. Minimum defaults to 1. Preferred defaults to minimum and maximum to preferred. |
| `mode` | `serial` for a single CPU, `workers` or `threads`. Defaults to `workers` for a maximum above one and `serial` otherwise. |
| `memory_gib` | Exact whole-GiB request, from 1 to the host's maximum, unless a lower minimum is specified. One GiB is 2³⁰ bytes. |
| `memory_min_gib` | Requires `memory_gib`. A value from 1 through the target permits any whole-GiB grant between them. |
| `expected_gib` | Optional expected use, from 1 to the target. This hint alone cannot reduce the floor. |
| `small_job` | Boolean, default false. [Small normal jobs](small-jobs.md) with a family and a 1 GiB estimate can use a strict 2 GiB grant. |
| `estimate_s` | Optional duration hint in seconds at the preferred CPU grant, 1–86400. It never sets a deadline. |
| `queue_s` | Monotonic admission budget in seconds, 0–86400. Defaults to 240 for light and 480 otherwise. Zero tries once without queue retries. |
| `timeout_s` | Hard execution budget in seconds, 1–86400, default 600. Queue time does not consume it. |
| `family`, `size_band` | Optional opaque workload labels. Like `team`, use 1–24 lowercase ASCII letters, digits, underscores or hyphens, starting with a letter or digit. |
| `job_id`, `attempt_id`, `run_id` | Optional opaque identifiers with the same alphabet, 1–64 characters. Use synthetic or random identifiers. Keep secrets, source names and paths out of all labels. |

Each explicit JSON field takes precedence over its legacy counterpart.
Otherwise the request inherits `OS_CHECK_CLASS`, `OS_CHECK_TEAM`,
`OS_CHECK_PRIORITY` and exact `OS_CHECK_MEMORY_GIB` (then `OS_W2_MEMORY_GIB`).
Without a memory setting the light, normal and heavy defaults are 2, 4–8 and
4–20 GiB respectively, clipped to the host maximum. A light request above
4 GiB or one CPU moves to the normal lane. This also affects its queue default.

The queue deadline includes admission checks. A positive budget that expires
during a check prevents a subsequent launch. A blocking system call may finish
later than the budget. A deferral returns 75 without starting the child.

## Examples

The following object requests two to sixteen CPUs with eight preferred,
exactly 6 GiB, an estimate of 90 seconds and a hard 300-second timeout.

```json
{"version":1,"cpu_min":2,"cpu_preferred":8,"cpu_max":16,"mode":"workers","memory_gib":6,"estimate_s":90,"timeout_s":300}
```

This job can run with four workers when four CPUs remain in the slice.
The scope enforces the actual grant and the worker libraries use that
value as an upper bound. See [CPU and runtime limits](grants.md) for the
serial, worker and numerical thread modes and cleanup deadlines.

Invalid examples include `{"version":1,"memory_min_gib":4,"memory_gib":2}`,
`{"version":1,"cpu_min":8,"cpu_max":2}` and `{"version":1,"timeout_s":0}`.

## Queue compatibility

When `OS_CHECK_JOB` is absent, existing calls keep the three-integer ticket.
All current clients can read that format. A v1 ticket stores only the resolved
request fields. Its original monotonic timestamp stays in the name across all
scans. Other readers never apply their own environment to a submitted job.
Older clients can skip JSON tickets, so upgrade all callers before relying on
cross-version ordering. The same-account queue still requires trusted callers.
