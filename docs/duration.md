# When would the result arrive?

Enable duration advice explicitly. It compares already feasible offers for one
[resolved job](jobs.md) without submitting, reserving capacity or changing a
queued request. Recheck every choice at launch. A plan can become stale as
other callers arrive.

## Compare sizes offline

Pass one offer per fit-checked grant to `duration_advice.advise(spec, offers, observations)`.
Use seconds until start for `wait_s`, including zero for an immediate fit.
Use `None` for an unknown wait. To forecast waits in a fixed trace, replay
the same arrivals once per size with a single extra probe. Read that probe's
`waits_s` and `grants_gib`. Running all probes together would change the queue.

```python
from duration_advice import advise
from job_spec import parse_job

spec = parse_job('{"version":1,"team":"alpha","family":"compile","size_band":"medium",'
                 '"cpu_min":8,"cpu_preferred":16,"cpu_max":32,'
                 '"memory_gib":6,"estimate_s":45,"timeout_s":300}')
offers = [dict(cpus=n, memory_gib=6, wait_s=w, profile="dedicated")
          for n, w in [(8, 0), (16, 15), (32, 180)]]
print(advise(spec, offers))
```

With no history this example has just one hint, for 16 CPUs. To use observed
durations, pass the joined jobs from `history_report.read_events(lines)[0]` as
the third argument. No log is opened automatically. The optional keyword
`now` fixes the evaluation time in Unix seconds.

Alternatively, let the simulator produce the offers. This example uses
the same team throughout. Set `arrival_s` to the original arrival time
relative to the beginning of the trace.

```python
from duration_advice import compare_replay
from replay import Job, Node

existing = [Job(0, 180, cpu=16), Job(0, 15, cpu=8)]
print(compare_replay(spec, existing, Node(cpu=32), [8, 16, 32], observations=[],
                     profile="dedicated", arrival_s=0))
```

* `observed` uses the historical median for a comparable family, size band,
  class, profile and CPU grant. The history policy requires at least five
  usable runs within 30 days. Check the sample count, age and P95. Offers
  below the observed memory recommendation receive a `memory_risk` warning
  and drop out of the ranking.
* `hint` uses the agent's `estimate_s` only at the preferred grant. A censored
  history suppresses that fallback. A serial run supplies no scaling curve.
* `unknown` leaves duration and finish time empty. Unknown waits, waits
  reaching the queue deadline, and median, P95 or fallback durations reaching
  the hard timeout are excluded from ranking. Zero-wait offers can still fit
  a try-now request.

The recommendation minimizes wait plus duration, preferring fewer CPUs on a
tie. Only options within both requested ranges appear. An exact memory
request has identical minimum and maximum. `hint_overrun_s` shows how much
the median exceeds the preferred-size hint. Every forecast is advisory.
The execution timeout and queue deadline stay independent.

The synthetic test starts with 16 CPUs busy for 180 s and eight more busy
for 15 s on a 32-CPU node. Five synthetic observations per size give these
medians. The result favors 16 CPUs.

| Logical CPUs | Wait (s) | Median service (s) | Estimated finish (s) |
| --- | --- | --- | --- |
| 8 | 0 | 100 | 100 |
| 16 | 15 | 60 | 75 |
| 32 | 180 | 48 | 228 |

## Protect aged work in replay

Pass `backfill=duration_advice.backfill` to `replay.simulate` for fixed
arrivals. Omitting it keeps the ordinary drain policy. The callback only
relaxes that drain when a younger job passes the resource checks and its
enforced timeout **plus cleanup** fits before the next possible release,
including pressure recovery. Each new placement recomputes the window.
`backfill_reason` explains the decision. A missing duration, a predicted
timeout or an uncertain bound keeps the drain. The simulator cuts off
overruns and reports `estimate_overruns` and `timeouts` separately.

One short job can also change which team gets the next turn. The optional
offline comparison runs the trace twice, once with ordinary drain and once
with bounded backfill. If the second schedule loses a start or increases
a wait that reaches the 45 s aging threshold, replay returns the baseline
with `backfill="protected_wait"`. In a three-team regression a five-second
job would otherwise push its own team's oldest wait from 99 to 114 s.
When arrivals depend on earlier results the baseline is retained with
`fixed_arrivals_required`. Accepted changes report `bounded`, and identical
waits report `unchanged`.

Live Linux jobs may finish early, alter each other's service times or take
longer to clean up than expected. Their hints cannot certify a release-free
interval. Live admission therefore retains its conservative policy.

Run `python3 -B -m unittest -q test_duration_advice` for the comparison.
In the two-CPU trace a 20 GiB exact request arrives at 1 s and starts at
90 s with either policy. Eight smaller jobs each take 4 s plus 0.5 s
cleanup despite 2 s estimates. All ten jobs finish without timeout.
Bounded backfill reduces simulated elapsed time from 128 s to 110 s
(281.25 to 327.27 attempts/hour). These rates describe this fixed trace
only. The suite separately checks an enforced timeout and a pressure change
that opens a slot before the first running job completes.
