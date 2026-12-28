# Replay a local arrival trace

Run from the checkout with Python 3.10 or newer. The simulator reads no live
queue, starts no commands and writes JSON to stdout. Keep the report local,
especially when it includes team labels or individual timing data.

```bash
python3 -B replay.py --jobs 12 --teams 2 --long-fraction 0
python3 -B replay.py --jobs 32 --teams 4 --agents 8 --stagger-s 0.5
python3 -B replay.py --jobs 32 --cpu 8 --width 2 --parallel-speedup 1.3 --speed 1.1
python3 -B replay.py "$HOME/.local/state/os-run-check/peaks.jsonl"
python3 -B -m unittest -q test_replay
```

The first run submits twelve six-second normal jobs together. Seed 51 and the
same arrival list are used for all three policies. These are synthetic results.

| Policy | Median wait (s) | P95 / worst wait (s) | Last completion (s) | Attempts/h |
|---|---:|---:|---:|---:|
| FIFO | 9 | 18 | 24 | 1800 |
| 5.1 model | 6 | 12 | 18 | 2400 |
| Candidate | 3 | 6 | 12 | 3600 |

FIFO holds the head for a fit and omits the light reserve. A 4 GiB normal
request can take the last 4 GiB and delay light feedback. The 5.1 model shares
flexible reservations and protects light work. The candidate also asks for
2 GiB for explicitly known small normal jobs with estimates up to 1 GiB.
Unspecified jobs and explicit memory bounds stay unchanged. A smaller grant
may be unsafe if that estimate was wrong. Replay cannot predict OOMs or verify
an outcome. With the default 20% chance of a long heavy job and seed 51,
32 attempts take 180 s under both the candidate and 5.1. FIFO takes 210 s
but has a lower worst wait of 150 s versus 162 s for both others.

## Inputs and assumptions

* Without a log, `--jobs`, `--teams`, `--seed` and `--long-fraction` generate a
  synthetic workload. Short jobs have a known small working set. Long jobs
  require 90 reference seconds. By default all arrive at time zero. A positive
  `--stagger-s` spaces starts of successive submitters. With `--agents N`, the
  next job from a sender is released on its preceding completion. Queue wait
  then begins at that release. Closed-loop runs can change later arrival times.
* With a log, workload generation flags have no effect. [History](history.md)
  groups JSONL by attempt. Each eligible finish contributes a fixed arrival
  approximated from UTC start minus `wait_s`, shifted to the first arrival.
  A missing start can be reconstructed from end minus wall time. This conflates
  some launch cost with arrival time. Legacy grants become exact memory requests
  and missing CPU widths default to serial. The report counts these assumptions,
  duplicate lines and exclusions. Missing service, clock reversals, OOM and
  possible timeout (including exit 124) are excluded. Other nonzero exits count
  as attempts. Treat the comparison as conditional on observable completions.
* `--cpu` is an aggregate budget in logical CPUs. For every policy the model
  reserves an entire width per job. This is a simplifying constraint on the
  shared 5.1 quota. Slots and physical core count are separate. Width does
  not accelerate work on its own. Supply a measured `--parallel-speedup` at
  that width and use `--speed` for a measured per-node factor. Try several
  factors to expose sensitivity. Log durations already reflect observed width.
* The Python API accepts `simulate([Job(0, 5), Job(0, 2, after=0)], Node())`.
  Times are seconds and memory values are GiB. The clock jumps between arrivals,
  aging, pressure recovery and completion. `Node` models pre-trace available
  memory, a host reserve, pool limit, total slots, PID budget and a bounded
  initial CPU or memory PSI interval. Counted use defaults to 0.5 GiB per
  scope. A hard ceiling is charged in full. Existing jobs contribute 32/64
  tasks for light/regular work and new jobs require room for 96/160.
* Production ordering, team labels, aging and pressure tiers are reused.
  Normal slot expansion and light protection are modeled explicitly for
  variable budgets. The quiet 24 GiB fixture is checked against live-policy
  functions in `test_replay`. The model uses high-quota pressure tiers and
  drains behind blocked aged requests. It omits changing PSI, correlated
  stall exceptions, quota feedback, contention during launch, real PID peaks
  and unobserved dependencies. Optional bounded backfill applies only to
  fixed arrivals with a timeout plus cleanup fitting before the next release
  or pressure recovery. Runtime estimates alone cannot authorize it.

## Reading the output

Wait P95 uses nearest rank. `waits_s`, `finish_s` and `grants_gib` follow
input order. Null means the job could not start. Check `unstarted` and
`pending_constraint` before comparing throughput. Timeouts end at the supplied
execution bound plus cleanup and count as completed attempts. Compare per-team
worst waits, last finishes and completed/submitted counts to see who waited.
`blocked_s` partitions elapsed periods in which no queued job could start,
using the first blocked candidate. It excludes ordinary service with an empty
queue. It cannot establish why a historical job actually waited.
