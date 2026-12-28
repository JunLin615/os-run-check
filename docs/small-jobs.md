# Small normal jobs

Opt in for a known workload family with a **whole-scope** expected peak of
1 GiB or less. The expectation includes all workers, descendants and runtime
overhead. Round up to whole GiB. Recheck this assumption when inputs, build
flags or worker counts change.

```bash
OS_CHECK_JOB='{"version":1,"class":"normal","family":"unit","expected_gib":1,"small_job":true}' \
  run-check python3 -m unittest -q test_check_pool
```

An eligible flexible normal request uses a 2 GiB default floor and a 2 GiB
target for admission. The original requested target remains visible. A
missing family, missing estimate, estimate above 1 GiB, other class or
omitted opt-in retains the ordinary policy. No command inspection infers
eligibility. An explicit minimum is binding. A minimum above 2 GiB disables
the reduction. An exact request, including a legacy exact hint, stays exact.

The admission snapshot records `expected_gib` (a hint), `reservation_gib`
(charged to the pool) and `ceiling_gib` (the scope limit). Reservation and
ceiling are always equal. Both are zero if this ticket has no grant.
`memory_reason` explains a grant with `small_job`, `contention`, `pressure`,
`pool_commitment`, `host_headroom`, `light_reserve`, `exact` or `full`.
Inspect `blocker` for a deferral. Pressure rules, the protected light lane,
growth to existing limits and the aged-job drain still apply.

## Synthetic comparison

Run `python3 -B -m unittest -q test_small_jobs test_reservations`.
Four scopes reserve 8, 4, 4 and 4 GiB in a 24 GiB pool. A 4 GiB scope
finishes at 50 s. At submission and completion, the test calls the real
selection policy. The following jobs run independently in that fixture.

| Expected / peak GiB | Opt in | Starts at 0 s | Wait s | Grant GiB | High crossings | OOM risk | Unserved at 50 s |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 / 0.5 | off | 0 | 50 | 6 | 0 | 0 | 0 |
| 1 / 0.5 | on | 1 | 0 | 2 | 0 | 0 | 0 |
| 4 / 5 | off or on | 0 | 50 | 6 | 1 | 0 | 0 |
| 1 / 3 | off | 0 | 50 | 6 | 0 | 0 | 0 |
| 1 / 3 | on | 1 | 0 | 2 | 1 | 1 | 0 |

Each synthetic peak above 75% of its grant counts as one high crossing.
A peak above the limit flags OOM risk. Real kernel event counts and OOM
kills require a Linux run. The test also grows all five reservations to
their limits and checks that the remaining 2 GiB stays protected. In a
separate stream of new arrivals, an aged exact request starts at the first
4 GiB completion.

An underestimate can turn a successful job into an OOM. Remove `small_job`
or request an appropriate exact limit before retrying. Rollback changes
future submissions only. Running scopes and queued requests retain their
original terms.
