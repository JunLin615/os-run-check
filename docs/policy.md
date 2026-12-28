# Worker limits

The default `workstation` profile retains the [5.1 desktop limits](algorithm.md)
on an unconstrained 8-core, 16-thread, 64 GiB host. A larger box still uses
those limits until all its clients opt into `OS_CHECK_PROFILE=dedicated`.
Compare both proposals without changing a running slice.

```bash
./run-check --status
OS_CHECK_PROFILE=dedicated OS_CHECK_HEADROOM_GIB=8 ./run-check --status
```

Read `policy.host` for the online CPU count, allowed logical CPU count,
distinct allowed physical package/core pairs (null when unknown), host bytes
and tightest ancestor ceilings. Allowed CPUs are the intersection of online
CPUs, the caller's affinity and the destination's effective cpuset. CPU
percentages measure logical CPU time, with 100% equal to one CPU-second per
second. SMT siblings count separately in this budget. A slot counts one
admitted job. The quota is shared across slots.

## How budgets are derived

* The maximum CPU percentage is bounded by allowed logical CPUs times 100
  and each finite ancestor `cpu.max` above the destination slice. On the
  desktop, cap the 150/300/600% tiers individually. Dedicated tiers are
  one quarter, one half and all of the maximum, rounded down to whole
  percentages with a minimum of 1%. Baseline slot counts on a dedicated
  worker equal whole CPU-time units, with at least two slots and one fewer
  in each lane. This leaves room for short work. At intermediate and low
  quotas or elevated PSI the slot counts halve or quarter, respectively,
  down to one. Dedicated workers do not apply workstation-specific elastic
  or correlated-stall exceptions.
* `cpu_psi` and `memory_psi` list the three baseline PSI thresholds in
  increasing severity. The idle CPU estimate projects the global idle
  proportion onto allowed CPUs. Idle thresholds scale with quota, bounded
  to allow the highest tier above half idle on dedicated workers. This
  approximation cannot identify a busy subset of CPUs.
* Take the smaller of physical memory and finite ancestor `memory.max`
  values. The fixed reserve is a quarter of that value rounded up to GiB
  and capped at 16 GiB. Add optional headroom once. The remaining whole GiB
  are available to the pool, up to 24 GiB on workstations. Dedicated jobs
  may request up to the entire pool. Workstations retain the 20 GiB per-job
  cap. A large exact request can still need to age before protected space
  is released on an empty pool.
* Check pool commitments and available host memory **independently**.
  Available bytes are bounded by each ancestor's remaining bytes, including
  sibling use. Subtract the combined reserve and possible growth of existing
  jobs from available bytes. Compare this result with remaining pool space
  using the smaller value. For example, an 8 GiB parent with 2 GiB already
  used elsewhere, a 2 GiB fixed reserve and 1 GiB headroom allows a 5 GiB
  pool and currently has 3 GiB free for jobs.
* The PID ceiling is at most 576 on a desktop or 160 times total slots
  on dedicated workers, further limited by all finite ancestor
  `pids.max` values. Regular and light jobs receive up to 160 and 96
  tasks, capped at half and a third of the ceiling respectively. Admission
  also checks current ancestor PID room.

| Environment setting | Meaning |
| --- | --- |
| `OS_CHECK_PROFILE` | `workstation` (default) or `dedicated` |
| `OS_CHECK_HEADROOM_GIB` | Additional whole GiB protected alongside the fixed reserve, default 0 |
| `OS_CHECK_POOL_GIB` | Optional lower pool cap, minimum 2 GiB |
| `OS_CHECK_CPU_PERCENT` | Optional lower maximum CPU percentage, minimum 1 |
| `OS_CHECK_TASKS` | Optional lower pool task ceiling, minimum 16 to leave room for supervision |

Use unsigned decimal integers. Values above the derived maxima, a reserve
leaving less than 2 GiB or an unusable parent fail before launch. Inspect
`policy.constraints` for the binding limits, `effective_available_bytes` and
`ancestor_task_room` for live room, and `policy_matches` for the active
slice's saved policy. A null PID room means no finite ancestor PID ceiling.

A synthetic 128-core, 256-thread, 512 GiB host with no additional limits
admits a dedicated maximum of 25600%, 496 GiB and 256 slots. These values
describe ceilings. Use measured job outcomes to choose smaller overrides
before increasing concurrency on real hardware.

## Changing profiles

Use the same settings for every client sharing one account. Configuration
checks the live controls under the admission lock and records the effective
policy and slice inode in the local state directory's `policy.json`.
A conflicting caller fails before changing any controls. An unmarked 5.1
pool can migrate under its original workstation controls. Never mix active
old and new clients. Drain existing work, stop submitting, verify there are
no tickets or scopes and retire the idle slice before changing profiles.
Restart submissions with consistent settings. The same procedure returns to
the workstation profile. No running job's ceiling is changed.
