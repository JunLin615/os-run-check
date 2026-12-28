# Worker contract v1

The local adapter in [worker.py](../worker.py) calls the same foreground
function in the same process. It leaves argv, working directory, streams,
signal handling and return status with that function. No controller, listener,
network, or batch scheduler is required. `OS_CHECK_BACKEND` defaults to
`local`. The local CLI rejects other values with exit 64. It has no registered
remote endpoint. A caller must select a separate configured entry point for
remote work. Changing a team label never selects a machine.

## Handoff

An embedding controller explicitly supplies `backend="worker"`, a `Worker`
adapter and a `Submission` to `foreground`. The worker advertises an opaque
worker ID, protocol versions, delegated CPU, memory and PID controllers,
runtimes and workspace types. Select the highest common implemented version
and require matching runtime and workspace capability before sending any
payload. A real destination must verify delegation and its live controls.
The in-memory fake uses declared capabilities and a scripted reply.

Use a stable job ID and a distinct attempt ID per execution. Both, and the
worker ID, match `[a-z0-9][a-z0-9_-]{0,63}`. Use synthetic opaque IDs, never
paths or encoded commands. Bind the same IDs to the versioned job specification
and lifecycle events. Send the command, job specification and pinned inputs
over the execution channel separately from scheduling metadata. The adapter
owns staging and translating the job specification for the destination.
The fake neither runs nor records commands.

| State | Meaning |
| --- | --- |
| submitted | Controller has issued this attempt. |
| accepted | Worker acknowledges ownership. Local admission is still required. |
| running | Worker confirms the child started. |
| completed | Child exit 0–255, including 75. |
| deferred | Child never started, exit 75. |
| failed | Confirmed pre-launch infrastructure failure with nonzero status. |
| cancelled | Cancellation confirmed, with a known launch flag. |
| unknown | Outcome unconfirmed, including a disconnect. No inferred exit. |

Results carry version, job ID, attempt ID, state, child-started flag and exit
code. An unmatched result or missing final status fails the foreground call.
Reconcile an uncertain attempt before any retry. Never retry locally just
because a worker failed to reply.

## Ownership

The controller reserves placement capacity and tracks one authoritative
attempt. The worker rechecks its queue, pressure, hard limits and remaining
deadline, then owns local reservations, timeouts, process cleanup and final
cgroup counters. The worker can still defer. Count measured work once per
attempt and preserve partial counters as partial. The adapter relays foreground
streams and cancellation. Keep logs free of argv, raw paths, environment
values and output.

A direct Linux adapter can stage a pinned workspace and call the local
runner on a trusted destination. A batch adapter can translate acceptance to
a scheduler job ID, forward streams, wait for accounting and confirm cleanup
through the scheduler. Both must check version and identity on the reply.
Transport authentication, durable leases and resource discovery belong in
those layers. The fake only exercises protocol decisions.

Run `python3 -B -m unittest -q test_worker` for the offline contract checks.
