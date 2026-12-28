# Accept a second Linux worker

Keep the local foreground command available throughout. The SSH client targets an explicitly selected trusted worker. The placement model and fake workers have no background controller. A local `run-check` invocation stays local.

## Offline rehearsal

```bash
python3 -B -m unittest -q test_worker test_placement test_workspace test_lease_store test_rollout
```

The [rollout test](../test_rollout.py) uses the production placement, workspace and lease interfaces. No command runs on a worker. A fixed queue alternates alpha and beta. Each submits a serial job, an exact 4 GiB job with expected exit 23, a longer exclusive benchmark and an interruption. Scripted services take 1, 2, 4 and 1 seconds including cleanup. Each worker advertises two logical CPUs, 4 GiB and **one** slot. Only three verified payloads per team count as useful. The second test loses a cancellation acknowledgement and restarts the supervisor. It checks that the slot stays occupied until cleanup is confirmed and that accounting records just one attempt.

| Fake workers | Arrival spacing | Maximum wait | Slowest team including cleanup |
| --- | --- | --- | --- |
| 1 | synchronous | 15 s | 16 s |
| 2 | synchronous | 7 s | 8 s |
| 1 | 1 s | 8 s | 16 s |
| 2 | 1 s | 2 s | 10 s |

These hand-calculated schedules check accounting, identity, artifact bytes, exits and equal progress under the prescribed order. Real scheduling, CPU time, SSH streaming, pressure and cleanup times require measurements. The fixture assumes equal worker speed and perfect duration hints. It offers no throughput forecast.

## Readiness and enrollment

1. Retain the current hardware unless measured demand justifies a trial. Complete the [single-host gate](benchmark.md) independently on each host. Require approved idle accounts, the same clean scheduler revision, an immutable dependency environment and matched input snapshots. Record the headroom, effective CPU quota, allowed CPUs, memory and PID limits, queue settings, pressure and available slots from `./run-check --status` on **each** worker. A worker can reject a controller offer at final local admission.
2. Confirm the checkout includes the explicit SSH client and the decision metadata interface. Run `python3 -B -m unittest -q test_remote_check` before live use. Verify v1 capabilities and delegated controllers. If an interface or a test environment is missing, mark the corresponding evidence skipped and continue locally.
3. Use an operator-enrolled unprivileged execution identity, a pinned host key verified out of band, a dedicated authorized key bound to the fixed worker entry point, and a private inventory outside every checkout. Follow the SSH worker enrollment procedure for the installed revision. Disable interactive sessions and forwarding for that key. Use only mutually trusted code and accounts. Commands execute with the worker account's access. Team names carry no authorization. No new listener or scheduler daemon is needed.
4. Choose distinct worker IDs, for example `east` and `west`. Use a single durable controller authority for all submitters. Align each worker policy's ID, user, dependency identity, resource ceilings and deadlines with the advertised configuration. Begin with the workstation profile. Keep the second worker draining until it passes an isolated canary. To run its canary, exclude it from ordinary routing, allow only the operator trial, then make it eligible for the matched batches.
5. For integrations using `Inventory`, register a fresh heartbeat generation and apply the [worker contract](workers.md). Use `offer`, revalidate at the destination with `accept` and release unused offers. Charge accepted work once. Exclude stale workers, and call `finish` only after confirmed cleanup. Direct SSH calls use the operator's explicit destination. They do not automatically use this in-memory inventory.

## Agent loop for the local queue

```bash
spec='{"version":1,"team":"alpha","mode":"workers","cpu_min":1,"cpu_preferred":2,"cpu_max":2,"memory_gib":2,"queue_s":0,"timeout_s":60}'
OS_CHECK_JOB="$spec" ./run-check --plan -- python3 -B -m unittest -q test_worker
```

A plan reserves nothing. For a ready plan or an acceptable reduced grant, submit the same elastic request once. A one-CPU grant is allowed here and 2 GiB remains exact. The launcher checks the actual fit again. If the plan is pending, continue other work and wait for a material capacity change before replanning. Resolve an impossible request explicitly.

```bash
out=$(mktemp -d)
rc=0
OS_CHECK_JOB="$spec" OS_CHECK_DECISION_FILE="$out/decision.json" \
  ./run-check -- python3 -B -m unittest -q test_worker || rc=$?
cat "$out/decision.json"
```

Inspect both the side file and `$rc`. A confirmed pre-launch deferral with `child_started=false` and exit 75 permits later resubmission. A child returning 75 ran. Do not retry a still-queued or uncertain attempt. Preserve the pending ticket rather than resubmitting it in a polling loop.

## Pinned remote canary

Use a disposable synthetic Git repository with a committed `sample.txt` containing `42` followed by a newline. From its root set `scheduler` to the absolute scheduler checkout and `inventory` to the approved private SSH configuration. Both workers must advertise the same dependency identity. The example requires a previously unused opaque job ID. Allocate a new ID only for a new logical check.

```bash
rev=$(git rev-parse HEAD)
out=$(mktemp -d)
cat > "$out/request.json" <<EOF
{
  "job":{"version":1,"job_id":"east-canary-01","attempt_id":"one",
         "team":"alpha","memory_gib":2,"queue_s":30,"timeout_s":60},
  "revision":"$rev","dependency":"py-v1","inputs":["sample.txt"],
  "artifacts":["answer.txt"],"stdin":"null"
}
EOF
/usr/bin/python3 -I "$scheduler/remote_check.py" --config "$inventory" \
  --worker east --request "$out/request.json" --result "$out/result.json" -- \
    /usr/bin/python3 -I -c '
from pathlib import Path
import sys
x = Path("sample.txt").read_bytes()
Path("answer.txt").write_bytes(x)
print(int(x))
print("done", file=sys.stderr)
'
```

Check stdout `42`, stderr `done`, exit 0, worker, job and attempt IDs, launched state, content ID and manifest revision. Verify the declared bytes and confirm the staging directory and scope are gone. Repeat on west with its own ID. Use only [selected Git inputs](workspace.md). Keep changes empty for matched comparisons, never stage unrelated files or credentials, and fail the trial on a missing manifest or a dependency mismatch. Keep result files private. Remote stdin here is disabled.

## Matched live batches

- Record an isolated service time per family and node first. Compare east alone, west alone, then both hosts, with identical source IDs, input sizes, dependency versions, CPU widths and exact memory requests. Alternate the initial team and swap the routing of teams to hosts across repetitions. Start one run synchronously, then repeat with one second between successive submissions. Preserve the client arrival trace.
- Use the offline case order. Exercise a one-CPU serial check, an exact-memory check with a known negative result, a longer bounded CPU workload and a disposable cancellable command. For exclusive runs, keep other work off that worker. Compare verified output, stderr, exit and declared artifact content for every successful dispatch. Measure wait separately from snapshot transfer, execution and time to verified feedback. Compare the slowest team and completed work per team. Stop on orphaned scopes, unexpected exits, OOMs, identity or output differences, excessive pressure or missing evidence.
- On an isolated attempt interrupt only its foreground client. Retain the reservation while its state is uncertain. After reopening the controller ledger verify the same ownership key, a single launch, a single accounting entry and eventual scope cleanup on the worker. A live disconnect or restart drill requires explicit test-host approval. Never simulate loss by changing a shared host service.
- Run [history analysis](history.md) on the bounded private log from each node and [replay](replay.md) each matching trace. Use actual isolated node speed factors. Replay is a fixed-arrival model. It cannot verify outcomes or establish observed PSI. Report missing or excluded attempts. Compare routing with the same hardware and arrivals, then vary measured speed separately. Increased performance on west alone can explain part of an apparent scheduling gain.

```bash
python3 -B history_report.py "$trial_log" --group team,class --format json
python3 -B replay.py "$trial_log" --speed "$node_speed"
```

Record these aggregate fields separately for east, west and both workers. Count unique verified logical checks over the same client elapsed interval. Include expected negatives and exclude cancellations, retried duplicates and incomplete checks. Sum complete CPU microseconds once per attempt and divide by 3.6 billion. Retain partial readings separately. Use the controller's monotonic clock for end-to-end durations.

| Evidence | Queue P50 / P95 / max | CPU-hours | Full memory PSI and coverage | Verified / h | Slowest team | Cleanup and duplicates |
| --- | --- | --- | --- | --- | --- | --- |
| Matched replay | pending | unknown unless modeled | unknown | unknown | pending | unknown |
| One live worker | pending | pending | pending | pending | pending | pending |
| Two live workers | pending | pending | pending | pending | pending | pending |

## Drain, recover and roll back

1. Stop new routing to the affected ID, mark the worker policy draining and call `Inventory.drain` where applicable. Revoke only unused offers. Reconcile queued, accepted, running and unknown attempts using both ledgers. Preserve the original controller database and worker database across restarts.
2. Verify each uncertain job against the enrolled worker and matching attempt. Use [lease reconciliation](leases.md) with authenticated observations when supported. A lost connection, a missing heartbeat or exit 70 alone proves no terminal state. The direct client has no automatic failover. If proof is unavailable, keep the reservation and escalate to the operator. Never submit the same work on a second node or locally to bypass uncertainty.
3. After terminal records, zero reservations, no live scopes, removed workspaces and collected artifacts, remove the drained inventory entry, retire the SSH enrollment through the operator and return new jobs to plain local `./run-check`. Check local status and verify a small local check independently.
4. Keep private logs, artifacts and raw results only for the approved review period. Rotate logs between trials. Preserve authoritative ledgers and deduplication records through the reconciliation and retry horizon. Never shorten that horizon by deleting a ledger. Publish reviewed aggregates only.

Live acceptance remains pending until both approved Linux hosts, enrolled identities, matched single-host results and successful recovery evidence are available.
