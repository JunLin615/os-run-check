# Read a local history

Run `history_report.py` directly. It reads one JSON Lines file into memory and never takes the admission lock. Keep the file on the local machine. Rotate between runs to bound offline analysis cost.

```bash
log="$HOME/.local/state/os-run-check/peaks.jsonl"
python3 -B history_report.py "$log" --group team,class --target-s 5
python3 -B history_report.py "$log" --group family,profile --format json \
  --since 2025-01-01T00:00:00Z --until 2025-01-02T00:00:00Z
python3 -B history_report.py "$log" --format csv --group team --gap-s 10
```

## Cohorts and units

The first CSV row contains the total. Further rows are groups. Structured cells use JSON. Each group key combines the requested dimensions. Missing labels appear as `(unknown)`. After 128 distinct groups additional keys go into `(other)`. Family is an explicitly supplied opaque workload family. A tool name alone cannot establish it.

The half-open window selects attempts by start time, or by terminal time for a pre-launch deferral, failure or cancellation. Whole-attempt counts and durations can cross window edges. Host sampling coverage is clipped to the window. Without bounds the report derives a window from inferred arrivals, services and sample horizons.

- Group events by scope, falling back to attempt ID. Keep the first occurrence of each event type. Count duplicate, unknown and malformed lines separately for the entire input, including a truncated tail. An attempt with only a start or guard records is incomplete. A later attempt with the same job ID counts as a retry even when the first one falls before the window. Legacy retry identity is unknown.
- Use monotonic `wait_s` and `wall_s` where available. A negative UTC delta raises the clock-drift count. A finished record with a duration can reconstruct a missing start. Without a duration, only a nonnegative start-to-finish UTC delta can fill the gap. Missing intervals are excluded from concurrency. Clock jumps and inferred timestamps can shift interval alignment.
- `wait_s`, `service_s` and `job_peak_gib` give sample count, median, nearest-rank P95 and maximum. Missing observations are excluded. The target defaults to 10 seconds. The reported fraction counts known waits strictly above it. Exit counts include recorded wrapper codes, including deferred 75. Inspect states and termination evidence before drawing conclusions about child outcomes.
- `observed_cpu_hours` sums available logical CPU time, including partial readings once. `partial_counters` counts readings without confirmed final counters. `matched_*` compares granted logical CPU time with measured consumption only for complete attempts having both a grant and a duration. The shared slice quota cannot establish an individual grant. Reservation GiB-hours use the actual memory ceiling times known service duration. Individual peaks never establish simultaneous usage.

## Interpreting overlap

`cumulative_wait_s` sums job-seconds, while `wait_union_s` measures elapsed seconds with any waiting attempt. Similarly, `busy_union_s` measures elapsed running time. `max_concurrent` counts overlapping measured services. The per-group versions consider only that group's jobs. `span_s` includes known idle gaps. Intervals are half-open.

`observed_wait_by_reason_s` sums the scheduler's reported last-observed attribution, including its unknown bucket. Legacy rows without that evidence contribute to `wait_without_breakdown_s`. Separately, `inferred_wait_while_busy_s` counts queue job-seconds coinciding with at least one service. Coincidence does not establish a blocker. Never add this estimate to the observed reasons.

For instance, the synthetic test has two checks waiting over seconds 0–4 and 2–6, then one deferral waiting over 6–11. Cumulative wait is 13 job-seconds over 11 elapsed seconds of waiting. Services overlap for two seconds. Six waiting job-seconds coincide with active jobs. Nine waiting job-seconds have explicit reason evidence.

## Sampling gaps

A start carrying host readings contributes one point. The reader also accepts optional `host-sample` rows with `utc` and one or more of `available_bytes`, `pool_bytes`, `host_cpu_psi`, `host_mem_psi`. No periodic collector is required. For an estimated coverage fraction, each point covers at most the next `--gap-s` seconds, default 10. Overlaps count once. Missing seconds, gap count and longest gap describe the remaining intervals. The sampled pool maximum uses observed `pool_bytes` alone. Sparse snapshots can miss spikes. Empty distributions and unobserved pool usage have null estimates.
