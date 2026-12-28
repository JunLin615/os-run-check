# Size a check from local history

Run this tool separately from the scheduler. It reads [local history](history.md) once per analysis, uses no admission lock and writes no cache. A check never scans history on startup. Nothing here submits a job or changes a request.

```bash
log="$HOME/.local/state/os-run-check/peaks.jsonl"
python3 -B recommend.py "$log" --family compile --size-band small \
  --profile workstation --class normal --cpus 1 --max-gib 20
```

Use the effective maximum from `run-check --status`. Supply `--exact-gib 6` to preserve an exact 6 GiB request. An exact request above the maximum is rejected. Compare `target_gib` and `recommended_gib` before adopting a suggestion. A true `constrained` means the target exceeds the supplied ceiling or exact value. Confirm that the job fits before using that value. Admission and enforcement remain authoritative.

## Evidence

The cohort matches opaque family, size band (including absence), workload class, granted logical CPUs and worker profile exactly. Changing any of those gives a fresh cohort. Use a new family or a separate file for other known configuration changes, such as a compiler upgrade. Avoid paths, command lines and private names.

The last 30 days must contain at least five comparable successful finished attempts with positive durations, memory peaks and complete final counters. Future records, clock reversals and missing evidence cannot train the estimator. No CPU scaling across widths is assumed.

- `observed` gives median, nearest-rank P95 and maximum service seconds. Memory advice rounds the larger of P95 peak plus 25% and the largest observed peak up to whole GiB, with a 2 GiB floor before constraints.
- `sparse`, `stale` and `missing` select class defaults of 2, 8 and 20 GiB for light, normal and heavy respectively. Sparse data can raise the fallback to the largest recent peak. A missing file is flagged. Other file errors are reported.
- `censored` means at least one recent OOM, timeout, memory-thrash stop or ambiguous exit 124 or 137. Ignore the stopped duration as a training value. Protect the largest known affected limit and recent peak in addition to the class default. A repeat may need more. Ambiguous exit codes alone do not prove a timeout.

`sample_count` counts usable completions in the window. `censored_count` counts excluded recent stops. `age_s` is the age of the newest comparable completion or censor, including stale history. All fallback modes withhold runtime estimates. A runtime estimate never changes the hard timeout.

## Check the advice on later arrivals

```bash
python3 -B recommend.py "$log" --family compile --size-band small \
  --profile workstation --class normal --cpus 1 --holdout-from 2025-01-01T00:00:20Z
```

Freeze training at the cutoff. Replay subsequent comparable arrivals inferred from start minus wait, skipping straddling jobs and rows without arrival evidence. Count later unusable outcomes and impossible historical exact limits as omissions. Both sides preserve fixed memory requests. For flexible work, compare the static class range with an explicit proposed whole-GiB reservation. A conservative fallback retains static behavior unless more memory is advised. Use `holdout(..., node=...)` for a custom [replay node](replay.md). The CLI uses the 5.1 baseline node.

For each policy report starts, unstarted requests, waits, the fraction of started grants below observed peak and the sum of positive grant-minus-peak differences in GiB across jobs. This sum measures excess reservation per batch. It cannot establish simultaneous memory use. Fixed-arrival replay holds durations constant and cannot predict the effect of a real OOM, a changed CPU grant or extra retries.

The synthetic test trains on five half-GiB runs. Six later arrivals include one unexpected 3 GiB peak. The 2 GiB advice reduces simulated P95 wait from 10 to 0 seconds and excess reservation from 22.5 to 7.5 GiB, while low estimates rise from zero to one in six. This is why a smaller ceiling needs review even for a familiar family.
