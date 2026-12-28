# Placing a job on one worker

[placement.py](../placement.py) is an in-process controller model for
[worker v1](workers.md). It uses synthetic destinations. It neither enrolls a
live machine nor dispatches commands.

```python
from job_spec import parse_job
from placement import Destination, Heartbeat, Inventory, Requirements
from worker import Capabilities

inventory = Inventory(stale_s=30, offer_s=5)
worker = Destination(Heartbeat(Capabilities("alpha"), 1, 8, 32, 4, speed=1.5, queue_s=2))
inventory.heartbeat(worker.current)
spec = parse_job('{"version":1,"job_id":"check","attempt_id":"first","estimate_s":30}')
decision = inventory.offer(Requirements.from_job(spec))
assert decision.estimates_s == {"alpha": 22.0}
assert inventory.accept(decision.offer, worker) is None
# In the model, explicitly confirm completion and cleanup.
assert inventory.finish(decision.offer, worker)
inventory.drain("alpha")
inventory.remove("alpha")
```

## Eligibility and ranking

Supply each destination's effective whole logical CPUs, usable pool GiB,
slot limit, committed CPUs, committed memory GiB and running job count.
Round capacity down and reservations up. Worker discovery and admission must
already account for parent limits, pressure and protected capacity. Include
worker ID, increasing generation, node class, runtime and workspace capabilities,
drain and exclusive flags. Each accepted job counts in these totals once.
Only the local scheduler can authorize a launch or enforce fairness.

The input is one concrete grant. `Requirements.from_job` takes a parsed
[v1 request](jobs.md) with both identities and defaults to preferred CPUs
and target GiB. A controller can evaluate an explicit smaller candidate
within the declared range. Exact memory stays fixed. Predictions do not
transfer to a different grant. The caller must submit the same candidate
it reserved, and release any declined offer.

The placement pass rejects stale or draining workers, mismatched capabilities
or required node class, and insufficient room on one node. An exclusive job
requires an idle worker and prevents other offers until released. Eligible
workers with comparable measurements rank first by `queue_s + estimate_s / speed`.
Speed is relative measured performance at this grant. No scaling with core
count is assumed. Missing speed, duration or queue data gives a null total.
Ties, including all-unknown totals, prefer a matching opaque cached content
key, then stable worker ID. Cache presence never establishes input identity.
Each decision includes rejection reasons, estimated seconds and the choice.

## Reservation lifetime

One controller lock serializes offers and simulated destination rechecks.
Use one `Destination` per worker. Submit increasing generations from that
same object. Staleness uses controller monotonic time since receipt. A replayed
generation cannot renew it. Update the destination with a newer generation
to simulate pressure or other jobs changing between offer and acceptance.

Pending offers consume capacity before the next placement. An unaccepted
offer expires at its deadline or can be withdrawn with `release`. Acceptance
checks the live destination and returns a rejection string or `None` on
success. A successful handoff replaces the pending charge with updated worker
totals. Expiry never releases accepted work. Only `finish` after confirmed
cleanup removes it. Drain revokes pending offers, blocks new ones and
allows accepted jobs to finish before removal.

Generation counters must increase across restarts. The model trusts aggregate
worker reports and keeps state in memory. A real transport needs authenticated
enrollment, durable ownership and per-attempt reconciliation before a retry.
The controller lock is limited to this simulation. Never hold it over a network
round trip.

Run `python3 -B -m unittest -q test_placement` for synthetic contention,
expiry, heterogeneous performance and accounting checks.
