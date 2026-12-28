# Compare capacity against queue targets

Run this offline with local JSONL or synthetic arrivals. The tool never
enrolls workers or alters live limits. Start with the current machine and
look for the smallest change that keeps each class within its wait target.

```bash
python3 -B capacity.py --scenario cpu --agents 6 8 --teams 1 2 --headroom 0 --normal-s 5
python3 -B capacity.py --scenario reservations --agents 6 --headroom 0
python3 -B capacity.py --scenario pressure --agents 6 --headroom 0
python3 -B capacity.py --scenario low --agents 8 --headroom 0
python3 -B capacity.py "$HOME/.local/state/os-run-check/peaks.jsonl" --profiles fleets.json
python3 -B -m unittest -q test_capacity
```

Each synthetic submitter sends one ten-second attempt. Assignments alternate
across teams. CPU, reservation and pressure scenarios start together. Low
demand spaces attempts by twelve seconds. The following modeled P95 waits
are seconds at nominal speed with two teams and no extra headroom.

| Scenario | Agents | Current | Smaller known jobs | Double CPU | Double RAM and pool | Add second worker |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Two-CPU jobs | 8 | 20 | 20 | 10 | 20 | 10 |
| Known small jobs | 6 | 10 | 0 | 10 | 0 | 0 |
| Initial 20 s memory pressure | 6 | 30 | 30 | 30 | 20 | 10 |
| Low demand | 8 | 0 | 0 | 0 | 0 | 0 |

For the first row, adding RAM alone leaves CPU width binding. For the second,
doubling slots alone leaves the 2 GiB light reserve binding. A smaller grant
requires prior knowledge of the workload. An additional worker in the third
row starts free of pressure. The fourth row illustrates retaining the current
hardware. These examples are sensitivity checks. They make no claim about
verified outcomes, throughput on live nodes or the number of merged changes.

## Profiles and targets

A custom `fleets.json` replaces all built-ins. Put the observed configuration
first and set speed 1 on the reference machine. Example rates are illustrative.

```json
[
  {"name": "current", "nodes": [{"cpu": 6, "pool_gib": 24}], "cost_per_hour": 0.2, "watts": 100},
  {"name": "pair", "nodes": [{"cpu": 6}, {"cpu": 8, "speed": 1.15}], "cost_per_hour": 0.6, "watts": 250},
  {"name": "wide", "nodes": [{"cpu": 16, "slots": 16, "tasks": 2560, "free_gib": 96, "pool_gib": 64, "max_job_gib": 48}]}
]
```

* Use the [worker's effective budgets](policy.md). Each CPU unit is one
  logical CPU-second per second, independent of physical cores or slots.
  `observed_cpu_hours` sums available CPU counters, including partial counters.
  `cpu_samples` is the number available. This quantity differs from reserved
  widths times duration. Measure speed at the corresponding width and workload.
* `free_gib` defaults to 60 before this trace and `reserve_gib` to 16.
  `--headroom 0.1` leaves 10% of CPU and usable memory unplanned. Subtract the
  fixed reserve once, take the smaller of remaining memory and the pool, then
  apply this fraction. Both budgets round down to whole units. A machine with
  less than one unit left is unavailable. The per-job ceiling defaults to
  20 GiB. Above seven total slots the low-pressure model caps each lane at
  one fewer than the total. Adjust PID budgets independently.
* Use `--light-s`, `--normal-s`, `--heavy-s` to set class P95 wait targets.
  `--long-s 60 --max-long-wait-s 60` separately bounds the **worst** wait
  of jobs with at least 60 reference seconds. Among failing targets,
  `first_failure` names the earliest missed deadline. A job that cannot
  fit one node is flagged before queuing. `fragmentation` means aggregate
  capacity suffices across workers but no single worker fits. Per-job
  ceilings and aggregate shortfalls have separate reasons.
* `policy` defaults to the [5.1 replay model](replay.md). Use `candidate`
  for the small-job comparison. Imported explicit memory bounds are preserved.
  Fleet placement is a greedy partition by estimated outstanding CPU work
  and duration at each measured speed. Each node then runs the same replay.
  `blocked_node_s` can overlap across nodes. Runtime estimates use observed
  durations in these counterfactuals. Data transfer, dynamic node loss and
  changing workload mixes are outside the model.
* Supply a common currency per fleet-hour and average whole-fleet watts to
  compare elapsed cost and kWh, including idle time between bursts.

## When to trust a comparison

A profile is viable only when targets pass under nominal, slower and faster
speeds. `--speed-error 0.15` gives a ±15% sensitivity interval. This range
has no statistical coverage guarantee. For a chronological holdout, the
last quarter of observed arrivals is replayed on the current configuration
without extra planning headroom. Service predictions use medians of at least
three earlier observations with matching class, width and memory bounds,
completed before the split. The holdout starts with an empty queue, which
can underestimate waits across the cut. Compare its predicted and observed
P95 and the mean absolute error. The test trace has five simultaneous
held-out arrivals on a single CPU with waits of 0, 3, 6, 9 and 12 seconds.

The tool withholds a precise choice on synthetic data, excluded or malformed
records, fewer than 20 attempts, insufficient comparable history, or holdout
mean absolute error above the larger of one second and the normal wait target.
If eligible it retains a viable current fleet, otherwise it compares whole-run
costs only when every viable profile supplies a rate. Inspect the full viable
set alongside simulated bottlenecks. Replay omits OOM risk, and inaccurate
speed or memory assumptions can invalidate a result.
