# Recovering foreground attempts

[LeaseStore](../lease_store.py) records the authority to launch a job. It
implements the [worker v1 identities and results](workers.md). The ordinary
local command has no controller dependency. These APIs do not start services.

## One authority

Use one durable SQLite file on a local filesystem with reliable locks, in the
authority's existing private state directory. Every process deciding whether
to launch the same job must consult the same authority. A worker-local file
can deduplicate at that worker only. For multiple destinations, keep the
controller's placement authority across the entire job, in addition to each
worker's local admission and supervision. Never fail over to an empty ledger.

Bind a stable opaque job ID to one immutable request, including its pinned
inputs, before submission. Use a distinct attempt ID per try and bind it to
the chosen worker ID. The ledger stores these IDs, deadlines, cancellation
intent, status and final CPU microseconds. It never needs argv, paths, output
or environment data. The authenticated adapter must verify worker and attempt
identity on every observation. Labels alone confer no authority.

```python
from lease_store import Key, LeaseStore, Supervisor

store = LeaseStore(state_dir / "attempts.db", lease_s=30)
key = Key("job7", "try1", "node2")
owner = Supervisor(store, key, destination)
record = owner.start()
# On a heartbeat, or after reopening the database after a restart
record = owner.reconcile()
# On a foreground interrupt
record = owner.cancel()
```

The adapter supplies a destination with attempt-specific `start`, idempotent
`stop` and `observe` operations. Poll active attempts more frequently than the
lease interval. Persist worker results until reconciliation finishes. On
restart, recover the keys from `store.accounting().reservations`, reconnect to
the enrolled destinations and resume reconciliation. No heartbeat thread or
automatic retry is installed.

## Transitions and evidence

| Stored state | Reservation and recovery |
| --- | --- |
| submitted, accepted | Reserved. The authority may revoke an unused offer. At expiry it records a deferral with exit 75 and no child. |
| running | A single launch permit has been issued. Renew while supervised. Disconnect or lease expiry preserves the reservation as unknown. |
| unknown | Keep the attempt and its capacity. Obtain a fresh worker observation or verified terminal result. A heartbeat alone cannot revive it. |
| completed, failed, deferred, cancelled | Immutable terminal record. Release capacity and account once. Repeated identical reports are harmless. |

SQLite serializes decisions with short immediate transactions. The caller
that receives `True` from `claim_start` commits the permit **before** sending
any launch request. No other caller may send that request. Duplicate
`submit` returns the latest record even when a different attempt is proposed.
Use `Record.as_result()` on the wire. A permit with no confirmed child maps to
`unknown` until `reconcile_running` confirms the actual child or a terminal
report arrives. A crash between the permit and the send can leave uncertainty.
Absence of a process alone cannot prove that no launch is in flight.

The authority evaluates wall-clock seconds at each transaction so deadlines
survive restarts. A clock jump can change the timing of expiration. Even a
premature expiry cannot reissue a consumed permit. The worker still enforces
the execution timeout and reaps descendants independently of heartbeats.

Cancellation records intent before sending a stop. Reconnect repeats the
same attempt-specific stop until the destination confirms its actual result.
A completion that won the race can still be recorded. Report `cleaned=True`
only after verifying that no launch is pending and the matching scope and
its descendants are gone. An unverified stop, absent status or lost
acknowledgement retains the reservation. A delayed report from a superseded
attempt cannot overwrite a replacement.

Only `store.retry(key, new_key, safe_retry=True)` authorizes replacement of a
confirmed deferral or cancellation. Use it only when the operation is safe
to repeat, including any partial side effects. Reuse the job ID and choose a
fresh attempt ID. If the worker remains unreachable, keep the outcome
unknown and reconcile manually before allowing more work for that job.

`accounting(worker_id=None)` lists reserved attempts and sums confirmed
terminal CPU microseconds once per attempt. Missing counters have a separate
count. Retain terminal records through the entire deduplication and billing
window. Drain and reconcile before archiving the ledger and permanently
retire its job IDs. Never delete live state to resolve a stalled request.

## Offline verification

Run `python3 -B -m unittest -q test_lease_store`. Two simultaneous callers
receive one launch permit. A fake worker loses a cancellation acknowledgement
after deleting its scope. The controller retains one reservation through
restart, then releases it and accounts 25 CPU microseconds once on reconnect.
These tests use a temporary local database, a fake clock and simulated scopes.
Live transport failures and Linux process cleanup still need separate checks.
