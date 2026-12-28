# Optional team shares

Give all clients of an idle pool the same environment setting before the
first launch. As with a profile change, drain the pool before switching.

```bash
export OS_CHECK_TEAM_WEIGHTS='{"alpha":2,"beta":1}'
OS_CHECK_TEAM=alpha run-check python3 -m unittest -q test_check_pool
```

The mapping accepts 1–64 ordinary team names and integer weights 1–100.
Unlisted teams receive weight 1. The mapping participates in the shared
policy identity. Leave it unset to keep 5.1 lane rotation. Team names are
self-declared scheduling hints for a trusted account. They grant no
privileges or guaranteed resource allocation.

## Borrow and return

One team can use every available slot subject to ordinary fit checks.
While multiple teams wait, compare their **current reservations** across
both lanes. At each decision, sum running jobs, granted logical CPU-time
units and reserved bytes for each team. Count a legacy job as one CPU
unit for ranking. A completed job releases all three charges on the next
snapshot. Existing limits never change to reclaim another team's share.

```text
load = max(jobs / total_slots, granted_cpus / maximum_pool_cpus,
           reserved_bytes / pool_bytes) / weight
```

Use the policy ceilings for these denominators. Current pressure still
restricts admission. Among young requests with the same priority, the
team with the lower load has precedence. Break ties by empty light lane,
lane count, previous turn and request rank. Joint work keeps its priority
among young requests. The protected light reservation still applies.
Weights affect ordering only. They cannot grant an infeasible size.

## Age and long work

Before 45 s, ordinary fit checks may skip a blocked request. At 45 s
only the oldest ticket may start, across all teams and lanes.
If it cannot run, let existing work drain. An estimated short runtime
cannot promise completion before an old request could start. A long job
can therefore leave capacity idle while it waits for enough CPUs, memory
or a pressure change. Its original queue deadline remains binding.

## Synthetic example

Run `python3 -B -m unittest -q test_team_shares`. The test uses equal
weights on a worker with six logical CPUs of quota. Alpha initially
borrows all six CPUs in grants of 1, 1, 2 and 2 for 47–50 s. At 1 s beta
requests four CPUs and exactly 12 GiB for 6 s. Sixteen additional two-second
alpha jobs arrive every 3 s from 2 s through 47 s. All jobs advertise
an unreliable one-second estimate.

Beta starts at 49 s. Both teams' worst waits are 48 s. All 21 jobs run.
Assuming full use of each grant, alpha receives 325 logical CPU-seconds
(93.1%) and beta receives 24 (6.9%). Those shares reflect unequal offered
work. They do not forecast measured CPU use or prescribe a fixed split.
Separate cases compare simultaneous joint tickets, memory-heavy and
CPU-heavy incumbents, unequal weights and return to a single team.
