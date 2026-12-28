# Per-job CPU and runtime limits

Use a [v1 request](jobs.md) for an enforceable CPU ceiling. A CPU is one
logical CPU-second per second. It gives a rate limit, with no pinning or
guarantee of dedicated cores. The following job can start with two workers,
prefers four and has a three-minute execution deadline.

```bash
OS_CHECK_JOB='{"version":1,"cpu_min":2,"cpu_preferred":4,"mode":"workers","timeout_s":180}' \
  ./run-check python3 -m pytest -n auto
```

## Admission

The scheduler subtracts live scope grants from the current slice CPU quota,
rounds the remaining CPU time down to whole units and chooses the smaller of
that amount and the preferred count. The preference never exceeds the
declared maximum. The per-scope task limit also bounds the grant, allowing
three tasks for the supervisor, timeout and command. A light scope gets at
most one CPU. A request wider than one CPU uses the regular lane.

If the result falls below the minimum, the request waits with its original
age. A minimum that exceeds the worker's maximum is rejected before queuing.
For example, with a 600% slice and a running two-CPU scope, an elastic
2/8/16 request can receive four CPUs. An exact eight-CPU request cannot
run on that worker. At a lower shared quota the same elastic request can
wait or receive a smaller grant. Both passes of admission check the fit.

Each v1 scope sets `CPUQuota` to 100% per granted CPU and checks the kernel's
`cpu.max` before starting the command. Throttling the shared slice can still
reduce delivered CPU time. Running job limits stay fixed. Admission reads
active scopes again on every attempt. A failed launch with no scope leaves
no debit. A timed-out command still counts until the scope disappears.

Calls without a job specification retain the serial library defaults and
5.1 slot policy. A legacy regular scope shares the slice without its own
CPU ceiling. It counts as one CPU for new job sizing, so mixed workloads
can contend even when the sum of v1 ceilings fits. Legacy light jobs keep
their one-CPU cap.

## Child environment

`OS_CHECK_GRANTED_CPUS` reports the grant, or one for a legacy command.
The wrapper sets worker counts only after admission. Smaller positive
counts supplied by the caller are preserved.

| Mode | Worker pool limit | Numerical thread limit |
| --- | --- | --- |
| `serial` | 1 | 1 |
| `workers` | Grant | 1 per worker |
| `threads` | 1 | Grant |

Worker settings cover Rayon, uv concurrent builds, CMake, GNU Make and
pytest-xdist auto sizing. Numerical settings cover OpenMP, OpenBLAS, MKL,
BLIS and NumExpr. As before, GNU Make gets a fresh `-j` count. Independent
tools and explicit child arguments can start additional processes. The
scope's quota and task ceiling still apply to all descendants together.

## Execution and cleanup

`timeout_s` accepts 1 through 86400 seconds, default 600. GNU timeout starts
the execution clock with the command and allows 10 seconds after TERM
before KILL. From scope creation systemd limits the whole scope to
`timeout_s + 30` seconds, with a five-second stop grace. The guard is
limited to `timeout_s + 50` seconds so it can outlive cleanup. Slow setup
can leave less than the requested command time. The queue deadline and
the duration estimate do not change these limits.

The command's exit status passes through, including 75. The wrapper can
also defer before launch with 75. Check the decision or events to tell
these cases apart. GNU timeout can return 124 on expiry, which a child
could also return. An exit code alone does not prove the cause.

For a real Linux check use the opt-in `LiveChecks.test_v1_worker_quota_and_exit`
probe in `smoke_live.py` on an idle test account. It compares the granted
CPU count with `cpu.max`, probes the worker environment and checks exit 75.
Synthetic scope files exercise policy and command construction offline.
