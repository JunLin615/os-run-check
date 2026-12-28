# Ask whether a local check fits

Use the same command and [v1 request](jobs.md) for a plan and a submission.
For example, a job with a fixed 6 GiB ceiling can use between two and eight
logical CPUs. The example allows the scheduler to choose within that range.

```bash
spec='{"version":1,"job_id":"job7","attempt_id":"try1","cpu_min":2,"cpu_preferred":8,"memory_gib":6,"queue_s":20,"timeout_s":300}'
OS_CHECK_JOB="$spec" ./run-check --plan -- python3 -m unittest -q test_worker
```

The plan prints one JSON object and exits 0 for a valid query. It does not create
a slice, ticket, log or reservation, delete stale tickets, retune the quota or
run the command. It evaluates the same limits, lane rules, ordering and grants
as admission at one observed instant. The snapshot can race with a launch.
An inactive slice uses the conservative initial CPU tier. A positive queue
budget lets the caller sample and retune at launch. Invalid syntax returns 64.

Example on a workstation with two CPU units committed out of six

```json
{
  "decision_version": 1,
  "state": "reduced",
  "blocker": "cpu",
  "requested": {
    "class": "normal", "cpu_min": 2, "cpu_preferred": 8, "cpu_max": 8,
    "memory_min_gib": 6, "memory_gib": 6
  },
  "feasible": {"cpus": 4, "memory_gib": 6},
  "queue_age_s": 0,
  "child_started": false,
  "eta_s": null
}
```

| Plan state | What to do |
| --- | --- |
| `ready` | The preferred grant fits. Submit once if still useful. |
| `reduced` | The feasible grant respects every minimum and exact bound. Submit the elastic request if any permitted grant is acceptable. Otherwise change the minimum and replan. |
| `pending` | Inspect `blocker`. Continue unrelated work, then reconsider on a capacity change or after a bounded backoff with jitter. A cold worker may require one bounded submission to obtain a fresh CPU sample. |
| `impossible` | Review the per-job limits or pool policy. Retrying the unchanged request cannot fix this constraint. |

An unavailable grant is `null`. New probes have zero age. When both opaque IDs
match a live queued ticket, `already_queued` reports its original monotonic age.
Leave the original caller running. This queue check does not cover commands
which have already left the queue. Maintain one foreground owner per attempt.
The planner cannot predict the next release, so `eta_s` is null. With a v1
request, `OS_CHECK_DURATION_ADVICE=1` adds [duration advice](duration.md)
for the minimum and currently feasible widths. Only the preferred width can
use the supplied duration hint. No log is read on this path.

## Submit and distinguish both meanings of exit 75

```bash
dir=$(mktemp -d)
rc=0
OS_CHECK_JOB="$spec" OS_CHECK_DECISION_FILE="$dir/outcome.json" \
  ./run-check -- python3 -m unittest -q test_worker || rc=$?
cat "$dir/outcome.json"
```

Choose a new private file per attempt. The caller opens it exclusively before
queuing. Existing files are never overwritten. Read it **after** the wrapper
exits. Child stdout and stderr stay attached to the foreground command. A
positive `queue_s` keeps a single ticket throughout polling and revalidation.
Set `queue_s` to zero for one nonblocking admission attempt without retries.
Scope setup and command execution still take time.

The same fields accompany `state`, `exit`, `job_id`, `attempt_id`, `scope` and,
when available, `cpu_us` and `final_counters`. On a submission `queue_age_s`
records elapsed wait and `feasible` records the actual admission grant.

* `deferred`, exit 75 and `child_started=false` confirm that no payload ran.
  A later submission needs a new attempt ID and result path.
* `finished`, exit 75 and `child_started=true` mean the child returned 75.
  Handle its result like any other child exit.
* A failed or cancelled supervisor can produce `failed` or `cancelled`.
  Missing, empty or incomplete metadata, or a null start flag, leaves execution
  uncertain. Check the [event record](events.md) and cleanup before retrying.
  Signals, abrupt loss and a full disk can prevent a final write.
