# How to read an admission wait

The scheduler accumulates one fixed set of counters in memory for each caller. It writes them with lifecycle events. There is no event per poll. Count the breakdown once per attempt even when the finish event repeats it.

The legacy `wait_s` measures monotonic seconds from submission until the start of scope creation, deferral or interruption. `launch_s` separately measures time from the launch decision through scope visibility or launcher exit, including partial launch time if interrupted. It can overlap `wall_s`.

| Field | Meaning |
| --- | --- |
| `wait_attempts`, `attempts_by_reason` | Total polls and counts by observed outcome. A provisional winner and its recheck count as one poll. An interrupted poll counts under `sampling`. |
| `wait_by_reason_s` | Monotonic seconds attributed to each category, rounded to six decimal places. Absent keys count as zero. The sum agrees with millisecond-rounded `wait_s` within 1 ms. |
| `admission` | Most recent completed selection for this request. A transiently unavailable snapshot reports `unknown`. Lock misses have no fresh snapshot. |
| `last_blocked` | Most recent unsuccessful selection when available. A later successful admission retains this evidence. |

## Attribution and precision

The elapsed time from a poll outcome to the next attempt follows the **last observation**. Conditions may have changed during the retry delay. Attribute at most 2.1 seconds, the longest normal delay, to each observation. Count excess gaps, time before the first attempt and unavailable readings as `unknown`. `sampling` measures work inside a poll, including CPU sampling, configuration and revalidation. `lock` covers retry time following a failed nonblocking lock attempt. `ready` covers the handoff to launch.

For example, a synthetic run with 0.1 s before the first poll, one second each behind a lock, another ticket and a light reservation, then 0.22 s in sampling reports `wait_s = 3.32`. A subsequent 0.04 s scope launch stays separate. These are sampled intervals, so they cannot establish an exact time when a resource became available.

## Reading the snapshot

`blocker` describes the requesting ticket. `queue` means an earlier selection or drain prevented evaluation. If the ticket failed a fit check and another ticket won later in the same pass, the failed check remains visible with `other_winner = true`. A grant belongs only to the winner. A deferred poll ending with a missed lock reports `reason = lock`.

The snapshot includes `floor_gib`, `target_gib`, `grant_gib`, `committed_bytes` (live ceilings), `protected_bytes` (additional light-lane protection), `pool_limit_bytes`, `host_room_bytes` (available less host reserve and possible growth, before light protection), `tasks`, `task_cap`, `regular_cap`, `light_cap` and `total_cap`. No ticket path, command, output or environment enters the snapshot.

Pressure and guard rules, lane or total slots and task limits report `pressure`, `slots` or `tasks`. When the host room guard binds it reports `host_headroom`. For a rejected memory fit, compare the floor against unprotected pool room first (`pool_commitment`), then host room (`host_headroom`). When both fit except for light-lane protection, report `light_reserve`. For instance, a 4 GiB floor with 20 GiB committed in a 24 GiB pool fits before the 2 GiB light reserve. Its blocker is `light_reserve` even if another job receives a grant.
